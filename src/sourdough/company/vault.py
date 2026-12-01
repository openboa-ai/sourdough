"""Host-only CompanyVault (macOS Keychain & envref:, strictly outside SQLite and Agent Zone)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from typing import Any

from ..errors import AuthorizationRefused, DomainRefused
from ..foundation.contracts import MaskedSecret
from ..foundation.scrubbing import (
    scrub_secret_patterns_with_count,
    scrub_structured_value,
)

_KEYCHAIN_SERVICE = "ai.openboa.sourdough.vault"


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
        self._secrets_lock = threading.Lock()
        self._keychain_presence_cache: dict[str, tuple[float, bool]] = {}

    def _register_for_scrubbing(self, value: str) -> None:
        if len(value) >= 6:
            with self._secrets_lock:
                self._known_secrets.add(value)

    def has_secret(self, vault_key_ref: str, *, cache_ttl_s: float = 30.0) -> bool:
        """Non-blocking cached presence check for a vault_key_ref (avoids spawning security per tick)."""
        ref = (vault_key_ref or "").strip()
        if not ref:
            return False
        if ref.startswith("envref:"):
            var_name = ref[len("envref:") :].strip()
            if not var_name or not re.fullmatch(r"[A-Z0-9_]+", var_name):
                return False
            return bool(os.environ.get(var_name, ""))
        if ref.startswith("keychain:"):
            account = ref[len("keychain:") :].strip()
            if not account or not self._use_keychain:
                return False
            now_mono = time.monotonic()
            with self._secrets_lock:
                cached = self._keychain_presence_cache.get(account)
                if cached is not None and (now_mono - cached[0]) < cache_ttl_s:
                    return cached[1]
            raw = self._read_keychain(account)
            if raw:
                self._register_for_scrubbing(raw)
            present = bool(raw)
            with self._secrets_lock:
                self._keychain_presence_cache[account] = (now_mono, present)
            return present
        return False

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
        try:
            proc = subprocess.run(
                ["security", "-i"],
                input=stdin_cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=5.0,
            )
        except subprocess.TimeoutExpired as exc:
            raise DomainRefused("Timed out storing secret in Keychain") from exc
        err_text = (proc.stderr or "").strip()
        if proc.returncode != 0 or err_text:
            raise DomainRefused(
                f"Failed to store secret in Keychain: {err_text or proc.returncode}"
            )
        self._register_for_scrubbing(secret)
        with self._secrets_lock:
            self._keychain_presence_cache[clean_account] = (time.monotonic(), True)
        return f"keychain:{clean_account}"

    def delete_keychain_secret(self, account: str) -> bool:
        clean_account = (account or "").strip()
        if not clean_account or not self._use_keychain:
            return False
        try:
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
                timeout=5.0,
            )
        except subprocess.TimeoutExpired:
            return False
        with self._secrets_lock:
            self._keychain_presence_cache.pop(clean_account, None)
        return proc.returncode == 0

    def _read_keychain(self, account: str) -> str:
        if not self._use_keychain:
            return ""
        try:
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
                timeout=5.0,
            )
        except subprocess.TimeoutExpired:
            return ""
        if proc.returncode != 0:
            return ""
        return proc.stdout.rstrip("\r\n")

    def scrub_text_with_count(self, text: str) -> tuple[str, int]:
        """Strip invisible control chars and redact secrets; return (scrubbed_text, redacted_count)."""
        with self._secrets_lock:
            known_snapshot = sorted(self._known_secrets, key=len, reverse=True)
        return scrub_secret_patterns_with_count(text, extra_secrets=known_snapshot)

    def scrub_text(self, text: str) -> str:
        cleaned, _count = self.scrub_text_with_count(text)
        return cleaned

    def scrub_value(self, value: Any) -> Any:
        """Recursively redact secret keys and known vault values before logging or publishing."""
        return scrub_structured_value(
            value,
            text_scrubber=self.scrub_text,
            opaque_types=(MaskedSecret,),
        )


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

    def has_secret(self, vault_key_ref: str, *, cache_ttl_s: float = 30.0) -> bool:
        ref = (vault_key_ref or "").strip()
        if ref in self._store:
            return True
        if ref.startswith("envref:"):
            return super().has_secret(ref, cache_ttl_s=cache_ttl_s)
        return False

    def resolve_secret(self, vault_key_ref: str) -> MaskedSecret:
        ref = (vault_key_ref or "").strip()
        if ref in self._store:
            return MaskedSecret(self._store[ref])
        if ref.startswith("envref:"):
            return super().resolve_secret(ref)
        raise AuthorizationRefused(f"Vault secret not found: {ref}")


__all__ = ["CompanyVault", "InMemoryCompanyVault"]
