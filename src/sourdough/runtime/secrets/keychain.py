"""Scoped macOS KeychainSecretStore requiring an explicit per-instance service_name."""

from __future__ import annotations

import platform
import re
import subprocess

from sourdough.foundation.contracts.secrets import MaskedSecret
from sourdough.foundation.errors import (
    DomainRefused,
    ExternalTransportError,
    NotFoundError,
    ValidationFailedError,
)

_VALID_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class KeychainSecretStore:
    """Port 4 macOS Keychain adapter strictly scoped by per-instance service_name."""

    store_name = "keychain"

    def __init__(self, *, service_name: str) -> None:
        if not service_name or not service_name.strip():
            raise DomainRefused(
                "KeychainSecretStore requires an explicit per-instance keychain_service.",
                hint="Set secrets.keychain_service in config.json to isolate co-located instances.",
            )
        self._service = service_name.strip()

    def _ensure_macos(self) -> None:
        if platform.system() != "Darwin":
            raise DomainRefused(
                "KeychainSecretStore is only supported on macOS.",
                hint="Use FileSecretStore (/run/secrets) or EnvSecretStore on Linux.",
            )

    def _account(self, secret_ref_or_key: str) -> str:
        key = (
            secret_ref_or_key.removeprefix("keychain:")
            if secret_ref_or_key.startswith("keychain:")
            else secret_ref_or_key
        )
        if not _VALID_KEY_RE.fullmatch(key):
            raise ValidationFailedError(f"Invalid keychain secret key '{secret_ref_or_key}'.")
        return key

    def _run_security(
        self, args: list[str], *, capture_text: bool = False
    ) -> subprocess.CompletedProcess[str]:
        try:
            if capture_text:
                return subprocess.run(
                    ["/usr/bin/security", *args],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10.0,
                )
            return subprocess.run(
                ["/usr/bin/security", *args],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                check=False,
                timeout=10.0,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"Keychain security command timed out: {exc}") from exc
        except subprocess.SubprocessError as exc:
            raise ExternalTransportError(f"Keychain security command failed: {exc}") from exc

    def has_secret(self, secret_ref: str) -> bool:
        if platform.system() != "Darwin":
            return False
        try:
            account = self._account(secret_ref)
        except ValidationFailedError:
            return False
        res = self._run_security(["find-generic-password", "-s", self._service, "-a", account])
        return res.returncode == 0

    def resolve_secret(self, secret_ref: str) -> MaskedSecret:
        self._ensure_macos()
        account = self._account(secret_ref)
        res = self._run_security(
            ["find-generic-password", "-s", self._service, "-a", account, "-w"],
            capture_text=True,
        )
        if res.returncode != 0 or not res.stdout.strip():
            raise NotFoundError(
                f"Secret '{secret_ref}' not found in Keychain service '{self._service}'."
            )
        return MaskedSecret(res.stdout.strip())

    def put_secret(self, key: str, secret: str) -> str:
        self._ensure_macos()
        if not secret:
            raise ValidationFailedError("Secret value must be non-empty.")
        account = self._account(key)
        res = self._run_security(
            ["add-generic-password", "-U", "-s", self._service, "-a", account, "-w", secret],
            capture_text=True,
        )
        if res.returncode != 0:
            raise DomainRefused(f"Failed to store Keychain secret '{account}'.")
        return f"keychain:{account}"

    def delete_secret(self, key: str) -> bool:
        self._ensure_macos()
        account = self._account(key)
        res = self._run_security(["delete-generic-password", "-s", self._service, "-a", account])
        return res.returncode == 0
