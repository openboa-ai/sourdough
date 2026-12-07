"""Cohesive Connector OAuth 2.1 PKCE state lifecycle & async code exchange (REQ-CONN-02)."""

from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.connectors import ConnectorService
from sourdough.company.connectors.oauth_tokens import (
    discover_oauth_metadata,
    exchange_oauth_code,
)
from sourdough.foundation.contracts.admin import OAuthCallbackDto, OAuthStartDto
from sourdough.foundation.contracts.connector import OAuthConfig
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError

OAUTH_STATE_TTL_NS = 600 * 1_000_000_000


@dataclass(frozen=True, slots=True)
class _PendingOAuthState:
    connector_name: str
    verifier: str
    oauth: OAuthConfig
    redirect_uri: str | None
    created_at_ns: int


class ConnectorOAuthService:
    """Manages bounded PKCE S256 OAuth state tokens, RFC 9728 discovery & code exchange."""

    def __init__(
        self,
        *,
        connectors: ConnectorService,
        secrets_store: SecretStore | None = None,
        audit: AuditService | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._connectors = connectors
        self._secrets = secrets_store
        self._audit = audit
        self._clock: Clock = clock or SystemClock()
        self._oauth_states: dict[str, _PendingOAuthState] = {}

    async def _resolve_oauth_config(self, name: str) -> OAuthConfig:
        if hasattr(self._connectors, "resolve_oauth_config"):
            oauth = self._connectors.resolve_oauth_config(name)
            if oauth is not None:
                return oauth
        rec = self._connectors.get_connector(name)
        for item in self._connectors.list_catalog():
            if item.get("adapter_type") == rec.adapter_type and item.get("oauth_config"):
                raw = item["oauth_config"]
                return OAuthConfig(
                    authorize_url=str(raw["authorize_url"]),
                    token_url=str(raw.get("token_url") or ""),
                    scopes=tuple(str(s) for s in (raw.get("scopes") or ())),
                    pkce_required=bool(raw.get("pkce_required", True)),
                    client_id=str(raw["client_id"]) if raw.get("client_id") else None,
                    resource=str(raw["resource"]) if raw.get("resource") else None,
                    discovery_url=str(raw["discovery_url"]) if raw.get("discovery_url") else None,
                )
        server_url = (
            self._connectors.extract_discovery_url(name)
            if hasattr(self._connectors, "extract_discovery_url")
            else None
        )
        if server_url:
            discovered = await discover_oauth_metadata(
                server_url, http=self._connectors.build_http_client(name)
            )
            if discovered is not None:
                if hasattr(self._connectors, "persist_discovered_oauth"):
                    self._connectors.persist_discovered_oauth(name, discovered)
                persisted = (
                    self._connectors.resolve_oauth_config(name)
                    if hasattr(self._connectors, "resolve_oauth_config")
                    else None
                )
                return persisted or discovered
        raise ValidationFailedError(
            f"Connector '{name}' adapter '{rec.adapter_type}' does not have OAuth 2.1 configured.",
            hint="Configure oauth_authorize_url and oauth_token_url or enable RFC 9728 discovery.",
        )

    async def start_oauth(self, name: str, *, redirect_uri: str | None = None) -> OAuthStartDto:
        """Create PKCE S256 OAuth 2.1 authorization URL & bounded one-time state token."""
        oauth = await self._resolve_oauth_config(name)
        state_tok = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        if len(self._oauth_states) >= 64:
            self._oauth_states.pop(next(iter(self._oauth_states)), None)
        clean_redirect = redirect_uri.strip() if redirect_uri and redirect_uri.strip() else None
        self._oauth_states[state_tok] = _PendingOAuthState(
            connector_name=name,
            verifier=verifier,
            oauth=oauth,
            redirect_uri=clean_redirect,
            created_at_ns=self._clock.now_ns(),
        )
        params: dict[str, str] = {"response_type": "code", "state": state_tok}
        if oauth.client_id:
            params["client_id"] = oauth.client_id
        if clean_redirect:
            params["redirect_uri"] = clean_redirect
        if oauth.resource:
            params["resource"] = oauth.resource
        if oauth.scopes:
            params["scope"] = " ".join(oauth.scopes)
        if oauth.pkce_required:
            params["code_challenge"] = challenge
            params["code_challenge_method"] = "S256"
        sep = "&" if "?" in oauth.authorize_url else "?"
        return OAuthStartDto(
            name=name,
            state=state_tok,
            authorize_url=f"{oauth.authorize_url}{sep}{urlencode(params)}",
            token_url=oauth.token_url,
            scopes=oauth.scopes,
            pkce_required=oauth.pkce_required,
        )

    async def finish_callback(
        self,
        name: str | None,
        *,
        code: str,
        state_param: str,
        redirect_uri: str | None = None,
        actor_id: str = "board:owner",
    ) -> OAuthCallbackDto:
        """Validate PKCE state + 600s TTL, exchange code via SSRF client & persist token."""
        if not code.strip() or not state_param.strip():
            raise ValidationFailedError("OAuth callback requires non-empty 'code' and 'state'.")
        state_key = state_param.strip()
        entry = self._oauth_states.get(state_key)
        if entry is None or (name is not None and entry.connector_name != name):
            raise ValidationFailedError("Invalid or expired OAuth state parameter.")
        self._oauth_states.pop(state_key, None)
        target_name = entry.connector_name
        now_ns = self._clock.now_ns()
        if (now_ns - entry.created_at_ns) > OAUTH_STATE_TTL_NS:
            raise ValidationFailedError("Invalid or expired OAuth state parameter.")
        rec = self._connectors.get_connector(target_name)
        store = self._secrets or getattr(self._connectors, "secret_store", None)
        if not entry.oauth.token_url or not entry.oauth.client_id or store is None:
            raise PreconditionFailedError(
                f"OAuth token exchange is not configured for connector '{target_name}'."
            )
        envelope = await exchange_oauth_code(
            entry.oauth,
            code=code.strip(),
            code_verifier=entry.verifier,
            redirect_uri=redirect_uri or entry.redirect_uri,
            http=self._connectors.build_http_client(target_name),
            now_ns=now_ns,
        )
        raw_key = (
            rec.secret_ref.split(":", 1)[1]
            if rec.secret_ref and ":" in rec.secret_ref
            else (rec.secret_ref or f"connector_{target_name}_oauth")
        )
        stored_ref = store.put_secret(raw_key, envelope.to_json())
        if (
            hasattr(self._connectors, "resolve_oauth_config")
            and hasattr(self._connectors, "persist_discovered_oauth")
            and self._connectors.resolve_oauth_config(target_name) is None
        ):
            self._connectors.persist_discovered_oauth(target_name, entry.oauth, actor_id=actor_id)
        if rec.secret_ref != stored_ref or rec.auth_kind != "oauth2":
            self._connectors.patch_connector(
                target_name,
                {"auth_kind": "oauth2", "secret_ref": stored_ref},
                actor_id=actor_id,
            )
        if self._audit is not None:
            self._audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action="connector.oauth_callback",
                    resource=f"connector:{target_name}",
                    outcome="allowed",
                    reason_code="oauth_token_stored",
                    metadata={
                        "adapter_type": rec.adapter_type,
                        "secret_ref": stored_ref,
                        "has_refresh_token": bool(envelope.refresh_token),
                    },
                )
            )
        return OAuthCallbackDto(name=target_name, connected=True, adapter_type=rec.adapter_type)
