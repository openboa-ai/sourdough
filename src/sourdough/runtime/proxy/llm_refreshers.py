"""Upstream LLM OAuth token refreshers (Codex 3-field JSON & config-driven OAuth2)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

from sourdough.foundation.contracts.proxy import RefreshedLlmCredential
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.oauth import compute_expiry_ns, extract_jwt_claims, extract_jwt_exp_ns
from sourdough.runtime.proxy.llm_codec import ProviderEndpoint

DEFAULT_CODEX_REFRESH_URL = "https://auth.openai.com/oauth/token"
DEFAULT_CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
_PERMANENT_ERROR_TOKENS = (
    "invalid_grant",
    "refresh_token_expired",
    "refresh_token_reused",
    "refresh_token_invalidated",
)


class LlmOAuthRefreshError(Exception):
    """Structured failure raised by an upstream LLM OAuth token refresher."""

    def __init__(self, message: str, *, permanent: bool, reason_code: str) -> None:
        super().__init__(message)
        self.message = message
        self.permanent = permanent
        self.reason_code = reason_code


class LlmOAuthRefresher(Protocol):
    """Protocol for upstream LLM OAuth token refresh implementations."""

    def supports(self, endpoint: ProviderEndpoint, raw_secret: str) -> bool: ...

    async def refresh(
        self,
        endpoint: ProviderEndpoint,
        raw_secret: str,
        *,
        now_ns: int,
        client: httpx.AsyncClient,
        secret_store: SecretStore,
    ) -> RefreshedLlmCredential: ...


def parse_secret_json_obj(raw: str) -> dict[str, Any] | None:
    stripped = raw.strip()
    if not stripped.startswith("{"):
        return None
    try:
        parsed: Any = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def extract_refresh_token(raw_secret: str) -> str | None:
    obj = parse_secret_json_obj(raw_secret)
    if obj is None:
        return None
    tokens = obj.get("tokens")
    src = tokens if isinstance(tokens, dict) else obj
    rt = src.get("refresh_token")
    return rt.strip() if isinstance(rt, str) and rt.strip() else None


def extract_oauth_expiry_ns(raw_secret: str) -> int | None:
    obj = parse_secret_json_obj(raw_secret)
    if obj is None:
        return extract_jwt_exp_ns(raw_secret)
    exp_raw = obj.get("expires_at_ns")
    if isinstance(exp_raw, int) and not isinstance(exp_raw, bool) and exp_raw > 0:
        return exp_raw
    tokens = obj.get("tokens")
    src = tokens if isinstance(tokens, dict) else obj
    access = src.get("access_token")
    return extract_jwt_exp_ns(access) if isinstance(access, str) and access.strip() else None


def classify_refresh_error(status_code: int, body: bytes) -> LlmOAuthRefreshError:
    lower = body.decode("utf-8", errors="replace").strip().lower()
    if status_code in {400, 401}:
        for tok in _PERMANENT_ERROR_TOKENS:
            if tok in lower:
                return LlmOAuthRefreshError(
                    f"OAuth refresh rejected permanently ({tok}, HTTP {status_code}).",
                    permanent=True,
                    reason_code=tok,
                )
    return LlmOAuthRefreshError(
        f"OAuth refresh failed transiently (HTTP {status_code}).",
        permanent=False,
        reason_code=f"http_{status_code}",
    )


def _derive_account_id(*tokens: object) -> str | None:
    for tok in tokens:
        if not isinstance(tok, str) or not tok.strip():
            continue
        claims = extract_jwt_claims(tok)
        auth_obj = claims.get("https://api.openai.com/auth")
        if isinstance(auth_obj, dict):
            acc = auth_obj.get("chatgpt_account_id")
            if isinstance(acc, str) and acc.strip():
                return acc.strip()
        top = claims.get("chatgpt_account_id")
        if isinstance(top, str) and top.strip():
            return top.strip()
    return None


def _compute_expiry_ns(body: dict[str, Any], new_access: str, now_ns: int) -> int | None:
    return compute_expiry_ns(body.get("expires_in"), now_ns=now_ns, fallback_token=new_access)


def _resolve_codex_client_id(endpoint: ProviderEndpoint, src: dict[str, Any]) -> str:
    if endpoint.oauth and endpoint.oauth.client_id.strip():
        return endpoint.oauth.client_id.strip()
    for cand in (src.get("access_token"), src.get("id_token")):
        cid = extract_jwt_claims(cand).get("client_id") if isinstance(cand, str) else None
        if isinstance(cid, str) and cid.strip():
            return cid.strip()
    return DEFAULT_CODEX_CLIENT_ID


def _merge_codex_payload(
    parsed: dict[str, Any],
    src: dict[str, Any],
    body: dict[str, Any],
    *,
    now_ns: int,
    nested: bool,
) -> RefreshedLlmCredential:
    new_access = str(body["access_token"]).strip()
    new_rt = body.get("refresh_token")
    new_id = body.get("id_token")
    src["access_token"] = new_access
    if isinstance(new_rt, str) and new_rt.strip():
        src["refresh_token"] = new_rt.strip()
    if isinstance(new_id, str) and new_id.strip():
        src["id_token"] = new_id.strip()
    if not (isinstance(src.get("account_id"), str) and str(src["account_id"]).strip()):
        derived = _derive_account_id(new_access, src.get("id_token"))
        if derived:
            src["account_id"] = derived
    exp_ns = _compute_expiry_ns(body, new_access, now_ns)
    last_refresh = datetime.fromtimestamp(now_ns / 1_000_000_000, tz=UTC).isoformat()
    merged = (
        {**parsed, "tokens": src, "last_refresh": last_refresh}
        if nested
        else {**src, "last_refresh": last_refresh}
    )
    if exp_ns is not None:
        merged["expires_at_ns"] = exp_ns
    else:
        merged.pop("expires_at_ns", None)
    return RefreshedLlmCredential(
        raw_secret=json.dumps(merged, sort_keys=True), expires_at_ns=exp_ns
    )


class OpenAICodexOAuthRefresher:
    """Refreshes Codex OAuth JSON credentials via the 3-field JSON token endpoint (no scope)."""

    def supports(self, endpoint: ProviderEndpoint, raw_secret: str) -> bool:
        return endpoint.provider == "openai_codex" and extract_refresh_token(raw_secret) is not None

    async def refresh(
        self,
        endpoint: ProviderEndpoint,
        raw_secret: str,
        *,
        now_ns: int,
        client: httpx.AsyncClient,
        secret_store: SecretStore,
    ) -> RefreshedLlmCredential:
        _ = secret_store
        parsed = parse_secret_json_obj(raw_secret) or {}
        nested = isinstance(parsed.get("tokens"), dict)
        src = dict(parsed["tokens"]) if nested else dict(parsed)
        rt = str(src.get("refresh_token") or "").strip()
        client_id = _resolve_codex_client_id(endpoint, src)
        url = (
            os.environ.get("CODEX_REFRESH_TOKEN_URL_OVERRIDE", "").strip()
            or (endpoint.oauth.token_url if endpoint.oauth and endpoint.oauth.token_url else "")
            or DEFAULT_CODEX_REFRESH_URL
        )
        resp = await client.post(
            url,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            json={"client_id": client_id, "grant_type": "refresh_token", "refresh_token": rt},
        )
        if not (200 <= resp.status_code < 300):
            raise classify_refresh_error(resp.status_code, resp.content)
        body = parse_secret_json_obj(resp.text)
        if body is None or not isinstance(body.get("access_token"), str):
            raise LlmOAuthRefreshError(
                "Malformed Codex OAuth response.", permanent=False, reason_code="bad_payload"
            )
        return _merge_codex_payload(parsed, src, body, now_ns=now_ns, nested=nested)


class StandardOAuth2LlmRefresher:
    """Config-driven OAuth2 refresh_token refresher for providers declaring `endpoint.oauth`."""

    def supports(self, endpoint: ProviderEndpoint, raw_secret: str) -> bool:
        return (
            endpoint.oauth is not None
            and bool(endpoint.oauth.token_url)
            and extract_refresh_token(raw_secret) is not None
        )

    async def refresh(
        self,
        endpoint: ProviderEndpoint,
        raw_secret: str,
        *,
        now_ns: int,
        client: httpx.AsyncClient,
        secret_store: SecretStore,
    ) -> RefreshedLlmCredential:
        oauth = endpoint.oauth
        if oauth is None:
            raise LlmOAuthRefreshError(
                f"Provider '{endpoint.provider}' has no OAuth configuration.",
                permanent=True,
                reason_code="missing_oauth_config",
            )
        parsed = parse_secret_json_obj(raw_secret) or {}
        rt = extract_refresh_token(raw_secret) or ""
        payload: dict[str, str] = {"grant_type": "refresh_token", "refresh_token": rt}
        if oauth.client_id:
            payload["client_id"] = oauth.client_id
        if oauth.client_secret_ref:
            payload["client_secret"] = secret_store.resolve_secret(oauth.client_secret_ref).reveal()
        if oauth.body_format == "json":
            resp = await client.post(
                oauth.token_url, json=payload, headers={"Accept": "application/json"}
            )
        else:
            resp = await client.post(
                oauth.token_url, data=payload, headers={"Accept": "application/json"}
            )
        if not (200 <= resp.status_code < 300):
            raise classify_refresh_error(resp.status_code, resp.content)
        body = parse_secret_json_obj(resp.text)
        if body is None or not isinstance(body.get("access_token"), str):
            raise LlmOAuthRefreshError(
                "Malformed OAuth2 response.", permanent=False, reason_code="bad_payload"
            )
        new_access = body["access_token"].strip()
        new_rt = body.get("refresh_token")
        next_rt = new_rt.strip() if isinstance(new_rt, str) and new_rt.strip() else rt
        exp_ns = _compute_expiry_ns(body, new_access, now_ns)
        merged = dict(parsed)
        if isinstance(parsed.get("tokens"), dict):
            nested_tokens = dict(parsed["tokens"])
            nested_tokens["access_token"] = new_access
            nested_tokens["refresh_token"] = next_rt
            merged["tokens"] = nested_tokens
        else:
            merged["access_token"] = new_access
            merged["refresh_token"] = next_rt
        if exp_ns is not None:
            merged["expires_at_ns"] = exp_ns
        else:
            merged.pop("expires_at_ns", None)
        return RefreshedLlmCredential(
            raw_secret=json.dumps(merged, sort_keys=True), expires_at_ns=exp_ns
        )


__all__ = [
    "DEFAULT_CODEX_CLIENT_ID",
    "DEFAULT_CODEX_REFRESH_URL",
    "LlmOAuthRefreshError",
    "LlmOAuthRefresher",
    "OpenAICodexOAuthRefresher",
    "StandardOAuth2LlmRefresher",
    "extract_oauth_expiry_ns",
]
