"""Local per-company AES-256-GCM SecretStore adapter (`<company_dir>/vault.enc`)."""

from __future__ import annotations

import base64
import json
import os
import threading
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from sourdough.foundation.errors import (
    InvariantViolationError,
    NotFoundError,
    ValidationError,
)

if TYPE_CHECKING:
    import pathlib


def _safe_company(company_id: str) -> str:
    if (
        not company_id
        or company_id in {".", ".."}
        or "/" in company_id
        or "\\" in company_id
        or ".." in company_id
        or "\x00" in company_id
    ):
        raise ValidationError("invalid_company_id", f"Invalid company_id: {company_id!r}")
    return company_id


def _atomic_write_0600(path: pathlib.Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}.{threading.get_ident()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
        path.chmod(0o600)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class LocalAesGcmSecretStore:
    """Server-only per-company AES-256-GCM encrypted implementation of `SecretStore`."""

    def __init__(self, data_dir: pathlib.Path) -> None:
        """Initialize local encrypted secret store rooted at `data_dir`."""
        self._data_dir = data_dir
        self._lock = threading.RLock()

    def _paths(self, company_id: str) -> tuple[pathlib.Path, pathlib.Path]:
        cdir = self._data_dir / "companies" / _safe_company(company_id)
        return cdir / "vault.key", cdir / "vault.enc"

    def _load_or_create_key(self, key_path: pathlib.Path) -> bytes:
        if key_path.is_file():
            raw = key_path.read_bytes()
            if len(raw) != 32:
                raise InvariantViolationError(
                    "corrupt_vault_key", "Vault key length is not 32 bytes."
                )
            return raw
        key = os.urandom(32)
        _atomic_write_0600(key_path, key)
        return key

    def _load_map(self, enc_path: pathlib.Path) -> dict[str, dict[str, str]]:
        if not enc_path.is_file():
            return {}
        try:
            loaded = json.loads(enc_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvariantViolationError(
                "corrupt_vault_file", "Vault file could not be parsed as JSON."
            ) from exc
        if not isinstance(loaded, dict):
            raise InvariantViolationError("corrupt_vault_file", "Vault file is not a JSON object.")
        out: dict[str, dict[str, str]] = {}
        for k, v in loaded.items():
            if not isinstance(k, str) or not k or not isinstance(v, dict):
                raise InvariantViolationError(
                    "corrupt_vault_record",
                    f"Malformed secret record for key {k!r} in vault.enc.",
                )
            nonce = v.get("n")
            ct = v.get("c")
            if not isinstance(nonce, str) or not nonce or not isinstance(ct, str) or not ct:
                raise InvariantViolationError(
                    "corrupt_vault_record",
                    f"Missing or invalid nonce/ciphertext for key {k!r} in vault.enc.",
                )
            out[k] = {"n": nonce, "c": ct}
        return out

    def put(self, company_id: str, store_ref: str, plaintext: str) -> None:
        """Encrypt `plaintext` with AAD bound to `(company_id, store_ref)` atomically."""
        if not store_ref:
            raise ValidationError("invalid_store_ref", "Secret store_ref must not be empty.")
        with self._lock:
            key_path, enc_path = self._paths(company_id)
            key = self._load_or_create_key(key_path)
            vault = self._load_map(enc_path)
            nonce = os.urandom(12)
            aad = f"{company_id}:{store_ref}".encode()
            ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), aad)
            vault[store_ref] = {
                "n": base64.b64encode(nonce).decode("ascii"),
                "c": base64.b64encode(ct).decode("ascii"),
            }
            _atomic_write_0600(enc_path, json.dumps(vault, sort_keys=True).encode("utf-8"))

    def get(self, company_id: str, store_ref: str) -> str:
        """Decrypt and return plaintext in memory strictly for outbound dispatch."""
        with self._lock:
            key_path, enc_path = self._paths(company_id)
            if not key_path.is_file() or not enc_path.is_file():
                raise NotFoundError("secret_not_found", f"Secret ref not found: {store_ref}")
            key = self._load_or_create_key(key_path)
            vault = self._load_map(enc_path)
            entry = vault.get(store_ref)
            if entry is None:
                raise NotFoundError("secret_not_found", f"Secret ref not found: {store_ref}")
            nonce = base64.b64decode(entry["n"])
            ct = base64.b64decode(entry["c"])
            aad = f"{company_id}:{store_ref}".encode()
            try:
                pt = AESGCM(key).decrypt(nonce, ct, aad)
            except InvalidTag as exc:
                raise InvariantViolationError(
                    "secret_decrypt_failed",
                    f"Vault ciphertext authentication failed for {store_ref}.",
                ) from exc
            return pt.decode("utf-8")

    def delete(self, company_id: str, store_ref: str) -> bool:
        """Idempotently delete ciphertext at `store_ref`."""
        with self._lock:
            _, enc_path = self._paths(company_id)
            if not enc_path.is_file():
                return False
            vault = self._load_map(enc_path)
            if store_ref not in vault:
                return False
            del vault[store_ref]
            _atomic_write_0600(enc_path, json.dumps(vault, sort_keys=True).encode("utf-8"))
            return True

    def delete_company_secrets(self, company_id: str) -> None:
        """Irreversibly purge vault key and ciphertext file for `company_id`."""
        with self._lock:
            key_path, enc_path = self._paths(company_id)
            enc_path.unlink(missing_ok=True)
            key_path.unlink(missing_ok=True)
