"""Pure credential-header parsing, body normalization, and JSON/SSE token usage extraction."""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sourdough.foundation.config import LlmOAuthConfig
from sourdough.foundation.contracts.oauth import extract_jwt_claims
from sourdough.foundation.contracts.state_models import BillingMode
from sourdough.foundation.telemetry import inject_traceparent

HOP_BY_HOP_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "content-encoding",
        "accept-encoding",
        "authorization",
        "x-api-key",
        "x-goog-api-key",
        "chatgpt-account-id",
    }
)


@dataclass(frozen=True, slots=True)
class ProviderEndpoint:
    """Upstream provider routing, auth header normalization, and SecretRef binding."""

    provider: str
    upstream_base_url: str
    secret_ref: str
    auth_header: str = "Authorization"
    auth_prefix: str = "Bearer "
    billing_mode: BillingMode = "subscription"
    oauth: LlmOAuthConfig | None = None


def _extract_chatgpt_account_id(token: str) -> str | None:
    claims = extract_jwt_claims(token)
    auth_obj = claims.get("https://api.openai.com/auth")
    if isinstance(auth_obj, dict):
        acc = auth_obj.get("chatgpt_account_id")
        if isinstance(acc, str) and acc.strip():
            return acc.strip()
    top = claims.get("chatgpt_account_id")
    return top.strip() if isinstance(top, str) and top.strip() else None


def parse_credential_headers(endpoint: ProviderEndpoint, raw_secret: str) -> dict[str, str]:
    """Extract bearer/API-key auth plus optional OAuth account header from raw or JSON secret."""
    token = raw_secret.strip()
    extra: dict[str, str] = {}
    if token.startswith("{"):
        try:
            parsed = json.loads(token)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            tokens_obj = parsed.get("tokens")
            src = tokens_obj if isinstance(tokens_obj, dict) else parsed
            access = src.get("access_token") or parsed.get("OPENAI_API_KEY")
            if isinstance(access, str) and access.strip():
                token = access.strip()
            account_id = src.get("account_id")
            if isinstance(account_id, str) and account_id.strip():
                extra["ChatGPT-Account-Id"] = account_id.strip()
    if "ChatGPT-Account-Id" not in extra and (
        endpoint.provider == "openai_codex"
        or "chatgpt.com/backend-api/codex" in endpoint.upstream_base_url
    ):
        derived = _extract_chatgpt_account_id(token)
        if derived:
            extra["ChatGPT-Account-Id"] = derived
    extra[endpoint.auth_header] = f"{endpoint.auth_prefix}{token}"
    return extra


def normalize_upstream_body(endpoint: ProviderEndpoint, raw_body: bytes) -> bytes:
    """Ensure subscription OAuth Codex backend payloads carry store=false when omitted."""
    if not raw_body or "chatgpt.com/backend-api/codex" not in endpoint.upstream_base_url:
        return raw_body
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return raw_body
    if not isinstance(parsed, dict) or parsed.get("store") is False:
        return raw_body
    parsed["store"] = False
    return json.dumps(parsed, ensure_ascii=False).encode("utf-8")


def extract_tokens(payload: object) -> tuple[str, int, int, int, int]:
    """Extract (model, input, output, cached, reasoning) token counts from provider JSON."""
    if not isinstance(payload, dict):
        return "unknown", 0, 0, 0, 0
    raw_resp = payload.get("response")
    inner: dict[str, Any] = raw_resp if isinstance(raw_resp, dict) else payload
    model = str(inner.get("model") or payload.get("model") or "unknown")
    usage = inner.get("usage") or inner.get("usageMetadata") or payload.get("usage")
    if not isinstance(usage, dict):
        return model, 0, 0, 0, 0
    in_tok = int(
        usage.get("input_tokens")
        or usage.get("prompt_tokens")
        or usage.get("promptTokenCount")
        or 0
    )
    out_tok = int(
        usage.get("output_tokens")
        or usage.get("completion_tokens")
        or usage.get("candidatesTokenCount")
        or 0
    )
    in_details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
    out_details = usage.get("output_tokens_details") or usage.get("completion_tokens_details")
    cached = int(
        usage.get("cache_read_input_tokens")
        or usage.get("cachedContentTokenCount")
        or (in_details.get("cached_tokens", 0) if isinstance(in_details, dict) else 0)
        or 0
    )
    reasoning = int(
        usage.get("reasoning_tokens")
        or (out_details.get("reasoning_tokens", 0) if isinstance(out_details, dict) else 0)
        or 0
    )
    return model, in_tok, out_tok, cached, reasoning


def extract_tokens_from_body(body: bytes) -> tuple[str, int, int, int, int] | None:
    """Parse token usage from either a single JSON response body or an SSE event stream."""
    text = body.decode("utf-8", errors="ignore").strip()
    if not text:
        return None
    try:
        return extract_tokens(json.loads(text))
    except json.JSONDecodeError:
        pass
    best: tuple[str, int, int, int, int] | None = None
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        chunk = line[5:].strip()
        if not chunk or chunk == "[DONE]":
            continue
        try:
            parsed = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        candidate = extract_tokens(parsed)
        if candidate[1] or candidate[2] or best is None:
            best = candidate
    return best


@dataclass(frozen=True, slots=True)
class StreamRequest:
    """Normalized upstream LLM request specification shared across live SSE and buffered paths."""

    method: str
    url: str
    headers: dict[str, str]
    content: bytes
    agent_id: str
    shift_id: str
    endpoint: ProviderEndpoint
    base_headers: dict[str, str] | None = None
    initial_cred: str = ""
    router_reason: str | None = None


def build_base_upstream_headers(raw_headers: Mapping[str, str]) -> dict[str, str]:
    """Strip hop-by-hop/auth headers, disable upstream compression, and inject traceparent."""
    headers = {k: v for k, v in raw_headers.items() if k.lower() not in HOP_BY_HOP_HEADERS}
    headers["Accept-Encoding"] = "identity"
    inject_traceparent(headers)
    return headers


def resolver_accepts_profile(resolver: Callable[..., ProviderEndpoint | None] | None) -> bool:
    """Return True if an endpoint_resolver callable accepts a profile_ref parameter."""
    if resolver is None:
        return False
    try:
        params = list(inspect.signature(resolver).parameters.values())
    except TypeError, ValueError:
        return False
    return len(params) >= 2 or any(
        p.name == "profile_ref" or p.kind == inspect.Parameter.VAR_KEYWORD for p in params
    )
