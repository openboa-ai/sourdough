"""Host-only CompanyVault (macOS Keychain & envref:, strictly outside SQLite and Agent Zone)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Mapping
from typing import Any

from ..errors import AuthorizationRefused, DomainRefused
from ..foundation.contracts import MaskedSecret
from ..foundation.desk_fs import strip_invisible_control_chars

_KEYCHAIN_SERVICE = "ai.openboa.sourdough.vault"
_SECRET_KEY_RE = re.compile(
    r"(secret|token|password|passwd|api[_-]?key|authorization|credential|private[_-]?key|cookie)",
    re.I,
)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.I)
_URL_BASIC_AUTH_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")
_URL_RE = re.compile(r"https?://[^\s<>\"')]+")
_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "api_key",
        "apikey",
        "key",
        "secret",
        "password",
        "access_token",
        "auth",
        "sig",
        "signature",
    }
)
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_CREDENTIAL_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_-])AKIA[0-9A-Z]{16}"),
    re.compile(r"(?<![A-Za-z0-9_-])ASIA[0-9A-Z]{16}"),
    re.compile(r"(?<![A-Za-z0-9_-])gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{10,}"),
)


def _scrub_url_query_secrets(text: str) -> tuple[str, int]:
    """Redact sensitive percent-decoded query parameters (>= 8 chars) inside HTTP(S) URLs."""
    redacted_total = 0

    def _replace_url(match: re.Match[str]) -> str:
        nonlocal redacted_total
        raw_url = match.group(0)
        trailing = ""
        while raw_url and raw_url[-1] in ".,;:!?":
            trailing = raw_url[-1] + trailing
            raw_url = raw_url[:-1]
        try:
            parsed = urllib.parse.urlsplit(raw_url)
        except ValueError:
            return match.group(0)
        if not parsed.query:
            return match.group(0)
        changed = False
        rebuilt_parts: list[str] = []
        for segment in parsed.query.split("&"):
            if "=" not in segment:
                rebuilt_parts.append(segment)
                continue
            raw_k, raw_v = segment.split("=", 1)
            decoded_k = urllib.parse.unquote_plus(raw_k).strip().lower()
            decoded_v = urllib.parse.unquote_plus(raw_v)
            if (
                decoded_k in _SENSITIVE_QUERY_KEYS
                and decoded_v != "[REDACTED]"
                and len(decoded_v) >= 8
            ):
                rebuilt_parts.append(f"{raw_k}=[REDACTED]")
                redacted_total += 1
                changed = True
            else:
                rebuilt_parts.append(segment)
        if not changed:
            return match.group(0)
        rebuilt = urllib.parse.urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                "&".join(rebuilt_parts),
                parsed.fragment,
            )
        )
        return rebuilt + trailing

    return _URL_RE.sub(_replace_url, text), redacted_total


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
        cleaned = strip_invisible_control_chars(text)
        total = 0

        cleaned, n = _BEARER_RE.subn(r"\1[REDACTED]", cleaned)
        total += n

        with self._secrets_lock:
            known_snapshot = sorted(self._known_secrets, key=len, reverse=True)
        for secret in known_snapshot:
            if secret and secret in cleaned:
                occ = cleaned.count(secret)
                cleaned = cleaned.replace(secret, "[REDACTED]")
                total += occ

        cleaned, n = _URL_BASIC_AUTH_RE.subn(r"\1[REDACTED]:[REDACTED]@", cleaned)
        total += n

        cleaned, n = _scrub_url_query_secrets(cleaned)
        total += n

        cleaned, n = _PEM_PRIVATE_KEY_RE.subn("[REDACTED]", cleaned)
        total += n

        for pattern in _CREDENTIAL_TOKEN_PATTERNS:
            cleaned, n = pattern.subn("[REDACTED]", cleaned)
            total += n

        return cleaned, total

    def scrub_text(self, text: str) -> str:
        cleaned, _count = self.scrub_text_with_count(text)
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
