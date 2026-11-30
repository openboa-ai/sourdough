"""Host-only CompanyVault (macOS Keychain & envref:, strictly outside SQLite and Agent Zone)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Mapping
from typing import Any

from ..errors import AuthorizationRefused, DomainRefused
from ..foundation.contracts import MaskedSecret

_KEYCHAIN_SERVICE = "ai.openboa.sourdough.vault"
_SECRET_KEY_RE = re.compile(
    r"(secret|token|password|passwd|api[_-]?key|authorization|credential|private[_-]?key|cookie)",
    re.I,
)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.I)


class CompanyVault:
    """Host-owned secret vault resolving opaque vault_key_ref handles into MaskedSecret.

    Supported reference formats:
    - ``keychain:<account>`` — macOS login Keychain generic password under service
      ``ai.openboa.sourdough.vault``.
    - ``envref:<ENV_VAR>`` — named environment variable on the trusted host process.
    """

    def __init__(
        self,
        *,
        service_name: str = _KEYCHAIN_SERVICE,
        use_keychain: bool | None = None,
    ) -> None:
        self._service_name = service_name
        self._use_keychain = (
            sys.platform == "darwin" if use_keychain is None else bool(use_keychain)
        )
        self._known_secrets: set[str] = set()

    def _register_for_scrubbing(self, value: str) -> None:
        if len(value) >= 6:
            self._known_secrets.add(value)

    def resolve_secret(self, vault_key_ref: str) -> MaskedSecret:
        """Resolve an opaque vault_key_ref into an ephemeral one-call MaskedSecret."""
        ref = (vault_key_ref or "").strip()
        if not ref:
            raise AuthorizationRefused("Empty vault_key_ref")

        if ref.startswith("envref:"):
            var_name = ref[len("envref:") :].strip()
            if not var_name or not re.fullmatch(r"[A-Z0-9_]+", var_name):
                raise DomainRefused(f"Invalid envref variable name: {var_name!r}")
            raw = os.environ.get(var_name, "")
            if not raw:
                raise AuthorizationRefused(
                    f"Vault secret envref:{var_name} is not configured"
                )
            self._register_for_scrubbing(raw)
            return MaskedSecret(raw)

        if ref.startswith("keychain:"):
            account = ref[len("keychain:") :].strip()
            if not account:
                raise DomainRefused("Invalid keychain account reference")
            raw = self._read_keychain(account)
            if not raw:
                raise AuthorizationRefused(
                    f"Vault secret keychain:{account} is not stored in Keychain"
                )
            self._register_for_scrubbing(raw)
            return MaskedSecret(raw)

        raise DomainRefused(f"Unsupported vault_key_ref scheme: {ref!r}")

    def has_secret(self, vault_key_ref: str) -> bool:
        try:
            secret = self.resolve_secret(vault_key_ref)
            _ = secret
            return True
        except (AuthorizationRefused, DomainRefused):
            return False

    def store_keychain_secret(self, account: str, secret: str) -> str:
        """Store or update a secret in macOS Keychain via stdin (never placing secret bytes in argv)."""
        clean_account = (account or "").strip()
        if not clean_account or not secret:
            raise DomainRefused("Keychain account and secret must be non-empty")
        if not re.fullmatch(r"[A-Za-z0-9._:@/-]+", clean_account):
            raise DomainRefused(
                f"Invalid Keychain account identifier: {clean_account!r}"
            )
        if not re.fullmatch(r"[A-Za-z0-9._:@/-]+", self._service_name):
            raise DomainRefused(
                f"Invalid Keychain service identifier: {self._service_name!r}"
            )
        if not self._use_keychain:
            raise DomainRefused("macOS Keychain is unavailable on this platform")
        secret_hex = secret.encode("utf-8").hex()
        stdin_cmd = (
            f'add-generic-password -U -s "{self._service_name}" '
            f'-a "{clean_account}" -X {secret_hex}\n'
        )
        proc = subprocess.run(
            ["security", "-i"],
            input=stdin_cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        err_text = (proc.stderr or "").strip()
        if proc.returncode != 0 or err_text:
            raise DomainRefused(
                f"Failed to store secret in Keychain: {err_text or proc.returncode}"
            )
        self._register_for_scrubbing(secret)
        return f"keychain:{clean_account}"

    def delete_keychain_secret(self, account: str) -> bool:
        clean_account = (account or "").strip()
        if not clean_account or not self._use_keychain:
            return False
        proc = subprocess.run(
            [
                "security",
                "delete-generic-password",
                "-s",
                self._service_name,
                "-a",
                clean_account,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0

    def _read_keychain(self, account: str) -> str:
        if not self._use_keychain:
            return ""
        proc = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                self._service_name,
                "-a",
                account,
                "-w",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return ""
        return proc.stdout.rstrip("\r\n")

    def scrub_text(self, text: str) -> str:
        cleaned = _BEARER_RE.sub(r"\1[REDACTED]", text)
        for secret in sorted(self._known_secrets, key=len, reverse=True):
            if secret and secret in cleaned:
                cleaned = cleaned.replace(secret, "[REDACTED]")
        return cleaned

    def scrub_value(self, value: Any) -> Any:
        """Recursively redact secret keys and known vault values before logging or publishing."""
        if isinstance(value, MaskedSecret):
            return "[REDACTED]"
        if isinstance(value, str):
            return self.scrub_text(value)
        if isinstance(value, Mapping):
            out: dict[str, Any] = {}
            for k, v in value.items():
                key_str = str(k)
                if _SECRET_KEY_RE.search(key_str):
                    out[key_str] = "[REDACTED]"
                else:
                    out[key_str] = self.scrub_value(v)
            return out
        if isinstance(value, list):
            return [self.scrub_value(item) for item in value]
        if isinstance(value, tuple):
            return [self.scrub_value(item) for item in value]
        return value


class InMemoryCompanyVault(CompanyVault):
    """Deterministic in-memory CompanyVault for offline unit and flow tests."""

    def __init__(self, initial: Mapping[str, str] | None = None) -> None:
        super().__init__(use_keychain=False)
        self._store: dict[str, str] = {}
        if initial:
            for k, v in initial.items():
                self.put(k, v)

    def put(self, vault_key_ref: str, secret: str) -> None:
        ref = (vault_key_ref or "").strip()
        if not ref or not secret:
            raise DomainRefused("vault_key_ref and secret must be non-empty")
        self._store[ref] = secret
        self._register_for_scrubbing(secret)

    def store_keychain_secret(self, account: str, secret: str) -> str:
        ref = f"keychain:{account.strip()}"
        self.put(ref, secret)
        return ref

    def delete_keychain_secret(self, account: str) -> bool:
        return self._store.pop(f"keychain:{account.strip()}", None) is not None

    def resolve_secret(self, vault_key_ref: str) -> MaskedSecret:
        ref = (vault_key_ref or "").strip()
        if ref in self._store:
            return MaskedSecret(self._store[ref])
        if ref.startswith("envref:"):
            return super().resolve_secret(ref)
        raise AuthorizationRefused(f"Vault secret not found: {ref}")


__all__ = ["CompanyVault", "InMemoryCompanyVault"]
