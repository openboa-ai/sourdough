"""Opaque SecretStore-backed AuthContext hiding raw secrets from external/ adapters."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Literal

from sourdough.foundation.contracts.secrets import SecretStore


class SecretStoreAuthContext:
    """Implements AuthContext with Bearer injection and multi-secret HMAC rotation ring."""

    def __init__(
        self,
        *,
        auth_kind: Literal["none", "bearer", "oauth2", "hmac"],
        secret_store: SecretStore,
        secret_ref: str | None,
    ) -> None:
        self.auth_kind = auth_kind
        self._secrets = secret_store
        self._secret_ref = secret_ref

    def _resolve_ring(self) -> list[str]:
        if not self._secret_ref:
            return []
        raw = self._secrets.resolve_secret(self._secret_ref).reveal()
        stripped = raw.strip()
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
                    return list(parsed)
            except json.JSONDecodeError:
                pass
        return [raw]

    def apply_outbound_headers(self, headers: dict[str, str]) -> None:
        if self.auth_kind in {"bearer", "oauth2"} and self._secret_ref:
            token = self._secrets.resolve_secret(self._secret_ref).reveal()
            headers["Authorization"] = f"Bearer {token}"

    def verify_hmac_sha256(self, payload: bytes, expected_hex_digest: str) -> bool:
        """Constant-time HMAC-SHA256 verification across current + rotated secret ring."""
        if not expected_hex_digest:
            return False
        for secret in self._resolve_ring():
            # Support standard_webhooks 'whsec_<b64>' keys as well as plain UTF-8 secrets.
            key_bytes = (
                base64.b64decode(secret.removeprefix("whsec_"))
                if secret.startswith("whsec_")
                else secret.encode("utf-8")
            )
            digest = hmac.new(key_bytes, payload, hashlib.sha256).digest()
            hex_cand = digest.hex()
            b64_cand = base64.b64encode(digest).decode("ascii")
            if hmac.compare_digest(hex_cand, expected_hex_digest) or hmac.compare_digest(
                b64_cand, expected_hex_digest
            ):
                return True
        return False
