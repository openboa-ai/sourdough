"""Tier-0 pure OAuth token envelope, JWT claim inspection & canonical secret-key helpers."""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class OAuthTokenEnvelope:
    """Structured OAuth 2.1 token stored inside Plane 1 SecretStore (never leaked to Plane 2)."""

    access_token: str
    refresh_token: str | None = None
    expires_at_ns: int | None = None
    token_type: str = "Bearer"
    scope: str = ""

    def to_json(self) -> str:
        payload: dict[str, Any] = {
            "access_token": self.access_token,
            "token_type": self.token_type,
        }
        if self.refresh_token:
            payload["refresh_token"] = self.refresh_token
        if self.expires_at_ns is not None:
            payload["expires_at_ns"] = self.expires_at_ns
        if self.scope:
            payload["scope"] = self.scope
        return json.dumps(payload, sort_keys=True)


def parse_oauth_envelope(raw: str) -> OAuthTokenEnvelope | None:
    """Parse structured JSON OAuth envelope; return None for plain non-JSON bearer tokens."""
    stripped = raw.strip()
    if not stripped.startswith("{"):
        return None
    try:
        obj: Any = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("access_token"), str):
        return None
    exp_raw = obj.get("expires_at_ns")
    exp_ns = int(exp_raw) if isinstance(exp_raw, int) and not isinstance(exp_raw, bool) else None
    rt = obj.get("refresh_token")
    return OAuthTokenEnvelope(
        access_token=obj["access_token"],
        refresh_token=rt if isinstance(rt, str) and rt.strip() else None,
        expires_at_ns=exp_ns,
        token_type=str(obj.get("token_type") or "Bearer"),
        scope=str(obj.get("scope") or ""),
    )


def extract_jwt_claims(token: str) -> dict[str, Any]:
    """Decode JWT payload claims without verifying signature (for exp/client_id/account_id)."""
    parts = token.strip().split(".")
    if len(parts) < 2 or not parts[1]:
        return {}
    segment = parts[1]
    padding = "=" * (-len(segment) % 4)
    try:
        decoded = base64.urlsafe_b64decode((segment + padding).encode("ascii"))
        claims: object = json.loads(decoded.decode("utf-8"))
    except ValueError, UnicodeError, binascii.Error, json.JSONDecodeError:
        return {}
    return claims if isinstance(claims, dict) else {}


def extract_jwt_exp_ns(token: str) -> int | None:
    """Return JWT `exp` claim converted to epoch nanoseconds, or None if absent/invalid."""
    exp = extract_jwt_claims(token).get("exp")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0:
        return int(exp * 1_000_000_000)
    return None


def normalize_secret_key(secret_ref_or_key: str) -> str:
    """Canonicalize SecretRef (`file:k`, `envref:k`, `keychain:k`) or bare `k` to bare key `k`."""
    cleaned = secret_ref_or_key.strip()
    if ":" in cleaned:
        _, bare = cleaned.split(":", 1)
        return bare.strip()
    return cleaned


__all__ = [
    "OAuthTokenEnvelope",
    "extract_jwt_claims",
    "extract_jwt_exp_ns",
    "normalize_secret_key",
    "parse_oauth_envelope",
]
