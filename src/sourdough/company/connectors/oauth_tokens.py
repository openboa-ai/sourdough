"""Async OAuth 2.1 token lifecycle, RFC 9728 discovery, code exchange & single-writer refresh."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlparse

from sourdough.foundation.contracts.connector import HttpClient, OAuthConfig
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import (
    ExternalTransportError,
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)

REFRESH_SKEW_NS = 60 * 1_000_000_000
_RESOURCE_META_RE = re.compile(r'resource_metadata="([^"]+)"')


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


def parse_www_authenticate_resource_metadata(header_value: str) -> str | None:
    """Extract RFC 9728 resource_metadata URL from a 401 WWW-Authenticate header."""
    match = _RESOURCE_META_RE.search(header_value or "")
    return match.group(1).strip() if match else None


def _parse_token_response(
    raw_body: bytes, *, now_ns: int, fallback_refresh: str | None = None
) -> OAuthTokenEnvelope:
    try:
        body: Any = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExternalTransportError(f"Malformed OAuth token response: {exc}") from exc
    if not isinstance(body, dict) or not isinstance(body.get("access_token"), str):
        err = body.get("error_description") or body.get("error") if isinstance(body, dict) else ""
        raise PreconditionFailedError(f"OAuth token endpoint returned no access_token ({err}).")
    expires_at_ns: int | None = None
    exp_in = body.get("expires_in")
    if isinstance(exp_in, (int, float)) and not isinstance(exp_in, bool) and exp_in > 0:
        expires_at_ns = now_ns + int(exp_in * 1_000_000_000)
    refresh = body.get("refresh_token")
    refresh_tok = (
        refresh.strip() if isinstance(refresh, str) and refresh.strip() else fallback_refresh
    )
    return OAuthTokenEnvelope(
        access_token=body["access_token"].strip(),
        refresh_token=refresh_tok,
        expires_at_ns=expires_at_ns,
        token_type=str(body.get("token_type") or "Bearer"),
        scope=str(body.get("scope") or ""),
    )


async def discover_oauth_metadata(
    server_url: str, *, http: HttpClient
) -> OAuthConfig | None:
    """Discover OAuth 2.1 endpoints via RFC 9728 WWW-Authenticate resource_metadata header."""
    resp = await http.request(
        "GET",
        server_url,
        headers={"Accept": "application/json, text/event-stream"},
        timeout_seconds=10.0,
    )
    www_auth = next(
        (v for k, v in resp.headers.items() if k.lower() == "www-authenticate"), ""
    )
    meta_url = parse_www_authenticate_resource_metadata(www_auth)
    if not meta_url:
        parsed = urlparse(server_url)
        meta_url = f"{parsed.scheme}://{parsed.netloc}/.well-known/oauth-protected-resource"
    prm_resp = await http.request(
        "GET", meta_url, headers={"Accept": "application/json"}, timeout_seconds=10.0
    )
    if prm_resp.status_code != 200 or not prm_resp.body:
        return None
    prm: Any = json.loads(prm_resp.body.decode("utf-8"))
    if not isinstance(prm, dict):
        return None
    auth_servers = prm.get("authorization_servers")
    if not isinstance(auth_servers, list) or not auth_servers:
        return None
    issuer = str(auth_servers[0]).rstrip("/")
    as_resp = await http.request(
        "GET",
        f"{issuer}/.well-known/oauth-authorization-server",
        headers={"Accept": "application/json"},
        timeout_seconds=10.0,
    )
    if as_resp.status_code != 200 or not as_resp.body:
        return None
    as_meta: Any = json.loads(as_resp.body.decode("utf-8"))
    if not isinstance(as_meta, dict):
        return None
    auth_url = as_meta.get("authorization_endpoint")
    token_url = as_meta.get("token_endpoint")
    if not isinstance(auth_url, str) or not isinstance(token_url, str):
        return None
    raw_scopes = prm.get("scopes_supported")
    scopes = tuple(str(s) for s in raw_scopes) if isinstance(raw_scopes, list) else ()
    return OAuthConfig(
        authorize_url=auth_url,
        token_url=token_url,
        scopes=scopes,
        pkce_required=True,
        resource=str(prm.get("resource") or server_url),
        discovery_url=meta_url,
    )


async def exchange_oauth_code(
    oauth: OAuthConfig,
    *,
    code: str,
    code_verifier: str,
    redirect_uri: str | None,
    http: HttpClient,
    now_ns: int,
) -> OAuthTokenEnvelope:
    """Exchange OAuth 2.1 authorization code + PKCE verifier for structured token envelope."""
    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": code_verifier,
    }
    if oauth.client_id:
        form["client_id"] = oauth.client_id
    if redirect_uri:
        form["redirect_uri"] = redirect_uri
    if oauth.resource:
        form["resource"] = oauth.resource
    resp = await http.request(
        "POST",
        oauth.token_url,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        content=urlencode(form).encode("utf-8"),
        timeout_seconds=15.0,
    )
    if not (200 <= resp.status_code < 300):
        detail = resp.body.decode("utf-8", errors="replace")[:200]
        raise PreconditionFailedError(
            f"OAuth token exchange failed with HTTP {resp.status_code}: {detail}"
        )
    return _parse_token_response(resp.body, now_ns=now_ns)


def _secret_key_from_ref(secret_ref: str) -> str:
    return secret_ref.split(":", 1)[1] if ":" in secret_ref else secret_ref


class OAuthTokenManager:
    """Single-writer pre-dispatch OAuth 2.1 refresher keyed by secret_ref (REQ-CONN-02)."""

    def __init__(self, secrets: SecretStore, *, clock: Clock | None = None) -> None:
        self._secrets = secrets
        self._clock: Clock = clock or SystemClock()
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, secret_ref: str) -> asyncio.Lock:
        lock = self._locks.get(secret_ref)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[secret_ref] = lock
        return lock

    async def ensure_fresh_token(
        self,
        *,
        secret_ref: str | None,
        oauth: OAuthConfig | None,
        http: HttpClient,
    ) -> bool:
        """Refresh expiring OAuth envelope once under lock before sync header injection."""
        if not secret_ref or oauth is None or not oauth.token_url:
            return False
        if not self._needs_refresh(secret_ref):
            return False
        async with self._lock_for(secret_ref):
            env = self._load_envelope(secret_ref)
            now_ns = self._clock.now_ns()
            if env is None or env.expires_at_ns is None or not env.refresh_token:
                return False
            if (env.expires_at_ns - now_ns) > REFRESH_SKEW_NS:
                return False
            form: dict[str, str] = {
                "grant_type": "refresh_token",
                "refresh_token": env.refresh_token,
            }
            if oauth.client_id:
                form["client_id"] = oauth.client_id
            if oauth.resource:
                form["resource"] = oauth.resource
            resp = await http.request(
                "POST",
                oauth.token_url,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
                content=urlencode(form).encode("utf-8"),
                timeout_seconds=15.0,
            )
            if not (200 <= resp.status_code < 300):
                raise PreconditionFailedError(
                    f"OAuth token refresh failed with HTTP {resp.status_code}."
                )
            refreshed = _parse_token_response(
                resp.body, now_ns=now_ns, fallback_refresh=env.refresh_token
            )
            self._secrets.put_secret(_secret_key_from_ref(secret_ref), refreshed.to_json())
            return True

    def _load_envelope(self, secret_ref: str) -> OAuthTokenEnvelope | None:
        try:
            raw = self._secrets.resolve_secret(secret_ref).reveal()
        except NotFoundError, ValidationFailedError:
            return None
        return parse_oauth_envelope(raw)

    def _needs_refresh(self, secret_ref: str) -> bool:
        env = self._load_envelope(secret_ref)
        if env is None or env.expires_at_ns is None or not env.refresh_token:
            return False
        return (env.expires_at_ns - self._clock.now_ns()) <= REFRESH_SKEW_NS


def oauth_config_to_dict(oauth: OAuthConfig | None) -> Mapping[str, Any] | None:
    """Serialize an OAuthConfig dataclass into catalog JSON form."""
    if oauth is None:
        return None
    return {
        "authorize_url": oauth.authorize_url,
        "token_url": oauth.token_url,
        "scopes": list(oauth.scopes),
        "pkce_required": oauth.pkce_required,
        "client_id": oauth.client_id,
        "resource": oauth.resource,
        "discovery_url": oauth.discovery_url,
    }


__all__ = [
    "REFRESH_SKEW_NS",
    "OAuthTokenEnvelope",
    "OAuthTokenManager",
    "discover_oauth_metadata",
    "exchange_oauth_code",
    "oauth_config_to_dict",
    "parse_oauth_envelope",
    "parse_www_authenticate_resource_metadata",
]
