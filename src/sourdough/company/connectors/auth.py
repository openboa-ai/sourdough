"""Opaque SecretStore-backed AuthContext hiding raw secrets from external/ adapters."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Literal

from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.errors import UnauthorizedError, ValidationFailedError


def _secret_key_candidates(secret: str) -> tuple[bytes, ...]:
    """Return candidate HMAC key bytes supporting Standard Webhooks base64 & raw UTF-8 whsec_."""
    raw_bytes = secret.encode("utf-8")
    if secret.startswith("whsec_"):
        suffix = secret.removeprefix("whsec_")
        try:
            decoded = base64.b64decode(suffix, validate=True)
        except binascii.Error, ValueError:
            return (raw_bytes,)
        if decoded and decoded != raw_bytes:
            return (decoded, raw_bytes)
    return (raw_bytes,)


def _secret_key_bytes(secret: str) -> bytes:
    return _secret_key_candidates(secret)[0]


def _extract_bearer_token(raw: str, *, is_oauth: bool) -> str:
    """Extract only access_token from structured OAuth JSON envelopes; never leak refresh_token."""
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            if is_oauth:
                raise ValidationFailedError(
                    "OAuth2 connector secret is malformed JSON; re-authorize connector."
                ) from None
            return raw
        if isinstance(parsed, dict):
            access = parsed.get("access_token")
            if isinstance(access, str) and access.strip():
                return access.strip()
            if is_oauth or "refresh_token" in parsed:
                raise ValidationFailedError(
                    "OAuth2 secret envelope missing required 'access_token'."
                )
    return raw


class SecretStoreAuthContext:
    """Implements AuthContext with Bearer/multi-header injection & opaque HMAC sign/verify."""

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

    def _resolve_json_object(self) -> dict[str, str]:
        if not self._secret_ref:
            raise UnauthorizedError("Connector secret_ref is not configured.")
        raw = self._secrets.resolve_secret(self._secret_ref).reveal()
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValidationFailedError(
                "Connector secret must be a JSON object when using structured header/field access."
            ) from exc
        if not isinstance(parsed, dict):
            raise ValidationFailedError("Connector secret JSON value must be an object.")
        out: dict[str, str] = {}
        for k, v in parsed.items():
            if isinstance(k, str) and isinstance(v, str):
                out[k] = v
        return out

    def apply_outbound_headers(
        self,
        headers: dict[str, str],
        *,
        header_map: Mapping[str, str] | None = None,
    ) -> None:
        if not self._secret_ref:
            return
        if header_map is not None:
            secret_fields = self._resolve_json_object()
            for header_name, field_name in header_map.items():
                val = secret_fields.get(field_name)
                if not val:
                    raise ValidationFailedError(
                        f"Connector secret missing required field '{field_name}'."
                    )
                headers[header_name] = val
            return
        if self.auth_kind in {"bearer", "oauth2"}:
            raw = self._secrets.resolve_secret(self._secret_ref).reveal()
            token = _extract_bearer_token(raw, is_oauth=(self.auth_kind == "oauth2"))
            headers["Authorization"] = f"Bearer {token}"

    def verify_hmac_sha256(self, payload: bytes, expected_hex_digest: str) -> bool:
        """Constant-time HMAC-SHA256 verification across current + rotated secret ring."""
        if not expected_hex_digest:
            return False
        for secret in self._resolve_ring():
            for key_bytes in _secret_key_candidates(secret):
                digest = hmac.new(key_bytes, payload, hashlib.sha256).digest()
                hex_cand = digest.hex()
                b64_cand = base64.b64encode(digest).decode("ascii")
                if hmac.compare_digest(hex_cand, expected_hex_digest) or hmac.compare_digest(
                    b64_cand, expected_hex_digest
                ):
                    return True
        return False

    def sign_hmac_sha256(
        self,
        payload: bytes,
        *,
        secret_field: str | None = None,
    ) -> str:
        """Compute lowercase hex HMAC-SHA256 opaquely inside Plane 1 (ADR-34)."""
        if not self._secret_ref:
            raise UnauthorizedError("Connector secret_ref is not configured for HMAC signing.")
        if secret_field is not None:
            secret_fields = self._resolve_json_object()
            secret = secret_fields.get(secret_field)
            if not secret:
                raise ValidationFailedError(
                    f"Connector secret missing required signing field '{secret_field}'."
                )
        else:
            ring = self._resolve_ring()
            if not ring:
                raise UnauthorizedError("Connector secret ring is empty.")
            secret = ring[0]
        return hmac.new(_secret_key_bytes(secret), payload, hashlib.sha256).hexdigest()
