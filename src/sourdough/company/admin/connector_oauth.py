"""Cohesive Connector OAuth 2.1 PKCE state lifecycle service (REQ-REF-15)."""

from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Any
from urllib.parse import urlencode

from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.connectors import ConnectorService
from sourdough.foundation.contracts.admin import OAuthCallbackDto, OAuthStartDto
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError

OAUTH_STATE_TTL_NS = 600 * 1_000_000_000


def _find_oauth_config(connectors: ConnectorService, adapter_type: str) -> dict[str, Any] | None:
    for entry in connectors.list_catalog():
        if entry.get("adapter_type") == adapter_type:
            cfg = entry.get("oauth_config")
            return cfg if isinstance(cfg, dict) else None
    return None


class ConnectorOAuthService:
    """Manages bounded PKCE S256 OAuth state tokens and fail-closed callback verification."""

    def __init__(
        self,
        *,
        connectors: ConnectorService,
        audit: AuditService | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._connectors = connectors
        self._audit = audit
        self._clock: Clock = clock or SystemClock()
        self._oauth_states: dict[str, tuple[str, str, int]] = {}

    def start_oauth(self, name: str) -> OAuthStartDto:
        """Create PKCE S256 OAuth 2.1 authorization URL & bounded one-time state token."""
        rec = self._connectors.get_connector(name)
        oauth = _find_oauth_config(self._connectors, rec.adapter_type)
        if oauth is None:
            raise ValidationFailedError(
                f"Connector '{name}' adapter '{rec.adapter_type}' does not support OAuth 2.1."
            )
        state_tok = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        if len(self._oauth_states) >= 64:
            self._oauth_states.pop(next(iter(self._oauth_states)), None)
        self._oauth_states[state_tok] = (name, verifier, self._clock.now_ns())
        scopes = tuple(str(s) for s in oauth.get("scopes", ()))
        params: dict[str, str] = {"response_type": "code", "state": state_tok}
        if scopes:
            params["scope"] = " ".join(scopes)
        if oauth.get("pkce_required", True):
            params["code_challenge"] = challenge
            params["code_challenge_method"] = "S256"
        sep = "&" if "?" in str(oauth["authorize_url"]) else "?"
        return OAuthStartDto(
            name=name,
            state=state_tok,
            authorize_url=f"{oauth['authorize_url']}{sep}{urlencode(params)}",
            token_url=str(oauth["token_url"]),
            scopes=scopes,
            pkce_required=bool(oauth.get("pkce_required", True)),
        )

    def finish_callback(
        self,
        name: str,
        *,
        code: str,
        state_param: str,
        actor_id: str = "board:owner",
    ) -> OAuthCallbackDto:
        """Validate PKCE state + 600s TTL and fail closed when token exchange is unavailable."""
        if not code.strip() or not state_param.strip():
            raise ValidationFailedError("OAuth callback requires non-empty 'code' and 'state'.")
        state_key = state_param.strip()
        entry = self._oauth_states.get(state_key)
        if entry is None or entry[0] != name:
            raise ValidationFailedError("Invalid or expired OAuth state parameter.")
        self._oauth_states.pop(state_key, None)
        _conn_name, _verifier, created_at_ns = entry
        if (self._clock.now_ns() - created_at_ns) > OAUTH_STATE_TTL_NS:
            raise ValidationFailedError("Invalid or expired OAuth state parameter.")
        rec = self._connectors.get_connector(name)
        if self._audit is not None:
            self._audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action="connector.oauth_callback",
                    resource=f"connector:{name}",
                    outcome="allowed",
                    reason_code="oauth_state_verified",
                    metadata={"adapter_type": rec.adapter_type, "token_exchange_configured": False},
                )
            )
        raise PreconditionFailedError(
            f"OAuth PKCE state verified for connector '{name}', "
            "but server-side token exchange is not configured.",
            hint=(
                "Store the provider OAuth token in SecretStore and patch the connector's "
                "'secret_ref' instead of relying on unconfigured token exchange."
            ),
        )
