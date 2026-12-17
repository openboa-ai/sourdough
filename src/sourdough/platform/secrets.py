"""AES-256-GCM server-side `SecretStore` and drain-safe `SecretScrubber`."""

from __future__ import annotations

import base64
import json
import os
import secrets
import threading
import urllib.parse
from typing import TYPE_CHECKING, Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from sourdough.domain.errors import InvariantError, NotFoundError, ValidationError
from sourdough.platform.host_files import atomic_write_bytes

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterable

_VAULT_AAD: Final[bytes] = b"sourdough-vault-v1"
_NONCE_BYTES: Final[int] = 12
_KEY_BYTES: Final[int] = 32
_REDACTED: Final[str] = "[REDACTED]"


class LocalAesGcmSecretStore:
    """Server-side AES-256-GCM encrypted secret vault (`vault.enc` + `0600` `vault.key`)."""

    def __init__(self, company_dir: pathlib.Path) -> None:
        """Load or generate the `0600` 256-bit vault key and decrypt existing vault."""
        self._dir = company_dir.resolve()
        self._dir.mkdir(parents=True, exist_ok=True)
        self._key_path = self._dir / "vault.key"
        self._vault_path = self._dir / "vault.enc"
        self._lock = threading.RLock()
        self._key = self._load_or_create_key()
        self._data: dict[str, dict[int, str]] = self._load_vault()

    def _load_or_create_key(self) -> bytes:
        if self._key_path.is_file():
            raw = self._key_path.read_bytes()
            if len(raw) != _KEY_BYTES:
                raise InvariantError("vault_key_corrupt", "vault.key must be exactly 32 bytes.")
            return raw
        key = secrets.token_bytes(_KEY_BYTES)
        atomic_write_bytes(self._key_path, key, mode=0o600)
        return key

    def _load_vault(self) -> dict[str, dict[int, str]]:
        if not self._vault_path.is_file():
            return {}
        raw = self._vault_path.read_bytes()
        if len(raw) <= _NONCE_BYTES:
            raise InvariantError("vault_corrupt", "vault.enc is truncated.")
        nonce, ciphertext = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
        try:
            plaintext = AESGCM(self._key).decrypt(nonce, ciphertext, _VAULT_AAD)
        except InvalidTag as exc:
            raise InvariantError("vault_decrypt_failed", "Failed decrypting vault.enc.") from exc
        parsed = json.loads(plaintext.decode("utf-8"))
        out: dict[str, dict[int, str]] = {}
        if isinstance(parsed, dict):
            for sid, versions in parsed.items():
                if isinstance(sid, str) and isinstance(versions, dict):
                    out[sid] = {int(v): str(val) for v, val in versions.items()}
        return out

    def _persist(self) -> None:
        serialized = {
            sid: {str(v): val for v, val in versions.items()}
            for sid, versions in self._data.items()
        }
        payload = json.dumps(serialized, sort_keys=True).encode("utf-8")
        nonce = os.urandom(_NONCE_BYTES)
        encrypted = nonce + AESGCM(self._key).encrypt(nonce, payload, _VAULT_AAD)
        atomic_write_bytes(self._vault_path, encrypted, mode=0o600)

    def put(self, secret_id: str, version: int, plaintext: str) -> None:
        """Encrypt and persist plaintext for `(secret_id, version)`."""
        if not plaintext or version < 1:
            raise ValidationError("invalid_secret", "Secret plaintext must be non-empty.")
        with self._lock:
            versions = self._data.setdefault(secret_id, {})
            versions[version] = plaintext
            self._persist()

    def get(self, secret_id: str, version: int | None = None) -> str:
        """Decrypt and return plaintext for `secret_id` (latest version if `version` is None)."""
        with self._lock:
            versions = self._data.get(secret_id)
            if not versions:
                raise NotFoundError("secret_not_found", f"Secret {secret_id!r} not in vault.")
            target_v = max(versions) if version is None else version
            if target_v not in versions:
                raise NotFoundError(
                    "secret_version_not_found",
                    f"Secret {secret_id!r} version {target_v} not found.",
                )
            return versions[target_v]

    def delete(self, secret_id: str) -> None:
        """Permanently purge all encrypted versions of `secret_id`."""
        with self._lock:
            if secret_id in self._data:
                del self._data[secret_id]
                self._persist()

    def list_versions(self, secret_id: str) -> tuple[int, ...]:
        """Return sorted persisted version numbers for `secret_id`."""
        with self._lock:
            return tuple(sorted(self._data.get(secret_id, ())))

    def active_plaintexts(self) -> tuple[str, ...]:
        """Return all persisted plaintexts for server-side scrubbing initialization."""
        with self._lock:
            return tuple(val for versions in self._data.values() for val in versions.values())


def _secret_variants(secret: str) -> tuple[str, ...]:
    if len(secret) < 4:
        return ()
    raw_bytes = secret.encode("utf-8")
    b64_std = base64.b64encode(raw_bytes).decode("ascii")
    b64_url = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
    url_enc = urllib.parse.quote(secret, safe="")
    unique = {secret, b64_std, b64_url, url_enc}
    return tuple(sorted(unique, key=len, reverse=True))


class SecretScrubber:
    """Drain-safe server-side secret scrubber retaining pre-rotation secrets until runs exit."""

    def __init__(self, initial_secrets: Iterable[str] = ()) -> None:
        """Initialize scrubber with active secret plaintexts."""
        self._lock = threading.RLock()
        self._active: dict[str, set[str]] = {}
        self._draining: dict[str, set[str]] = {}
        self._active_runs: set[str] = set()
        for idx, val in enumerate(initial_secrets):
            self.register_secret(f"init_{idx}", val)

    def register_secret(self, secret_id: str, plaintext: str) -> None:
        """Register or rotate a secret; old versions move to draining if runs are active."""
        with self._lock:
            prev = self._active.get(secret_id)
            if prev:
                for old_val in prev:
                    if old_val != plaintext and self._active_runs:
                        self._draining.setdefault(old_val, set()).update(self._active_runs)
            self._active[secret_id] = {plaintext} if plaintext else set()

    def revoke_secret(self, secret_id: str) -> None:
        """Move revoked secret to draining until all currently active runs finish."""
        with self._lock:
            prev = self._active.pop(secret_id, set())
            if self._active_runs:
                for old_val in prev:
                    self._draining.setdefault(old_val, set()).update(self._active_runs)

    def register_run(self, run_id: str) -> None:
        """Record an active run so secrets rotated/revoked during it remain scrubbed."""
        with self._lock:
            self._active_runs.add(run_id)

    def finish_run(self, run_id: str) -> None:
        """Mark `run_id` exited and drop drained pre-rotation secrets with zero remaining runs."""
        with self._lock:
            self._active_runs.discard(run_id)
            empty_keys: list[str] = []
            for val, runs in self._draining.items():
                runs.discard(run_id)
                if not runs:
                    empty_keys.append(val)
            for val in empty_keys:
                del self._draining[val]

    def tracked_secrets(self) -> tuple[str, ...]:
        """Return all active and draining raw secrets currently protected."""
        with self._lock:
            vals = {v for group in self._active.values() for v in group}
            vals.update(self._draining.keys())
            return tuple(sorted(vals, key=len, reverse=True))

    def contains_secret(self, text: str) -> bool:
        """Return True if `text` contains any active or draining secret or encoded variant."""
        for secret in self.tracked_secrets():
            for variant in _secret_variants(secret):
                if variant in text:
                    return True
        return False

    def scrub_text(self, text: str) -> str:
        """Replace all active and draining secret variants in `text` with `[REDACTED]`."""
        result = text
        for secret in self.tracked_secrets():
            for variant in _secret_variants(secret):
                if variant in result:
                    result = result.replace(variant, _REDACTED)
        return result
