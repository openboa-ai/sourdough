"""Transparent per-provider LLM Proxy with Plane 1 OAuth refresh lock & usage accumulation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import Response

from sourdough.foundation.contracts.proxy import PauseGuard, UsageRecordInput, UsageSink
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.state_models import BillingMode
from sourdough.foundation.errors import NotFoundError, SourdoughError
from sourdough.foundation.telemetry import inject_traceparent
from sourdough.runtime.proxy.actions import authenticate_shift, error_response
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry

_HOP_BY_HOP = frozenset(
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
        "authorization",
        "x-api-key",
        "x-goog-api-key",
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


@dataclass
class _UsageTotals:
    agent_id: str
    shift_id: str
    provider: str
    model: str
    billing_mode: BillingMode
    request_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0


def _extract_tokens(payload: Any) -> tuple[str, int, int, int, int]:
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
    cached = int(usage.get("cache_read_input_tokens") or usage.get("cachedContentTokenCount") or 0)
    reasoning = int(usage.get("reasoning_tokens") or 0)
    return model, in_tok, out_tok, cached, reasoning


def _extract_tokens_from_body(body: bytes) -> tuple[str, int, int, int, int] | None:
    text = body.decode("utf-8", errors="ignore").strip()
    if not text:
        return None
    try:
        return _extract_tokens(json.loads(text))
    except json.JSONDecodeError:
        pass
    # SSE stream fallback: scan data: JSON frames for the final usage summary.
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
        candidate = _extract_tokens(parsed)
        if candidate[1] or candidate[2] or best is None:
            best = candidate
    return best


class LlmProxyService:
    """Transparent Plane 1 LLM Proxy normalizing auth headers and serializing OAuth refreshes."""

    def __init__(
        self,
        *,
        endpoints: Mapping[str, ProviderEndpoint],
        secret_store: SecretStore,
        usage_sink: UsageSink | None = None,
        http_client: httpx.AsyncClient | None = None,
        oauth_refresher: Callable[[str], Awaitable[str]] | None = None,
        endpoint_resolver: Callable[[str], ProviderEndpoint | None] | None = None,
    ) -> None:
        self._endpoints = dict(endpoints)
        self._endpoint_resolver = endpoint_resolver
        self._secrets = secret_store
        self._usage_sink = usage_sink
        self._http = http_client
        self._oauth_refresher = oauth_refresher
        self._oauth_locks: dict[str, asyncio.Lock] = {}
        self._oauth_cache: dict[str, str] = {}
        self._shift_usage: dict[tuple[str, str, str, BillingMode], _UsageTotals] = {}

    def _resolve_endpoint(self, provider: str) -> ProviderEndpoint | None:
        if self._endpoint_resolver is not None:
            resolved = self._endpoint_resolver(provider)
            if resolved is not None:
                return resolved
        return self._endpoints.get(provider)

    async def _resolve_credential(self, endpoint: ProviderEndpoint, *, force_refresh: bool) -> str:
        if not force_refresh and endpoint.provider in self._oauth_cache:
            return self._oauth_cache[endpoint.provider]
        if force_refresh and self._oauth_refresher is not None:
            lock = self._oauth_locks.setdefault(endpoint.provider, asyncio.Lock())
            async with lock:
                refreshed = await self._oauth_refresher(endpoint.provider)
                self._oauth_cache[endpoint.provider] = refreshed
                return refreshed
        return self._secrets.resolve_secret(endpoint.secret_ref).reveal()

    def _record_turn(
        self,
        *,
        agent_id: str,
        shift_id: str,
        endpoint: ProviderEndpoint,
        body: bytes,
    ) -> None:
        extracted = _extract_tokens_from_body(body)
        if extracted is None:
            return
        model, in_tok, out_tok, cached, reasoning = extracted
        key = (shift_id, endpoint.provider, model, endpoint.billing_mode)
        totals = self._shift_usage.get(key)
        if totals is None:
            totals = _UsageTotals(
                agent_id=agent_id,
                shift_id=shift_id,
                provider=endpoint.provider,
                model=model,
                billing_mode=endpoint.billing_mode,
            )
            self._shift_usage[key] = totals
        totals.request_count += 1
        totals.input_tokens += in_tok
        totals.output_tokens += out_tok
        totals.cached_tokens += cached
        totals.reasoning_tokens += reasoning

    def flush_shift_usage(self, shift_id: str) -> list[UsageRecordInput]:
        """Flush accumulated token totals for one settled shift into UsageSink."""
        flushed: list[UsageRecordInput] = []
        for key in [k for k in self._shift_usage if k[0] == shift_id]:
            t = self._shift_usage.pop(key)
            rec = UsageRecordInput(
                agent_id=t.agent_id,
                shift_id=t.shift_id,
                provider=t.provider,
                model=t.model,
                billing_mode=t.billing_mode,
                request_count=t.request_count,
                input_tokens=t.input_tokens,
                output_tokens=t.output_tokens,
                cached_tokens=t.cached_tokens,
                reasoning_tokens=t.reasoning_tokens,
            )
            flushed.append(rec)
            if self._usage_sink is not None:
                self._usage_sink.record_shift_usage(rec)
        return flushed

    async def handle_proxy_request(
        self,
        request: Request,
        *,
        tokens: ShiftTokenRegistry,
        pause_guard: PauseGuard | None,
    ) -> Response:
        try:
            principal = authenticate_shift(request, tokens, pause_guard)
            provider = str(request.path_params["provider"])
            endpoint = self._resolve_endpoint(provider)
            if endpoint is None:
                raise NotFoundError(f"LLM proxy provider '{provider}' is not configured.")
            subpath = str(request.path_params.get("path", "")).lstrip("/")
            query = f"?{request.url.query}" if request.url.query else ""
            upstream_url = f"{endpoint.upstream_base_url.rstrip('/')}/{subpath}{query}"
            raw_body = await request.body()

            headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP_BY_HOP}
            inject_traceparent(headers)
            cred = await self._resolve_credential(endpoint, force_refresh=False)
            headers[endpoint.auth_header] = f"{endpoint.auth_prefix}{cred}"

            resp = await self._send(request.method, upstream_url, headers, raw_body)
            if resp.status_code == 401 and self._oauth_refresher is not None:
                cred = await self._resolve_credential(endpoint, force_refresh=True)
                headers[endpoint.auth_header] = f"{endpoint.auth_prefix}{cred}"
                resp = await self._send(request.method, upstream_url, headers, raw_body)

            if resp.status_code < 400:
                self._record_turn(
                    agent_id=principal.agent_id,
                    shift_id=principal.shift_id,
                    endpoint=endpoint,
                    body=resp.content,
                )
            out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP_BY_HOP}
            return Response(content=resp.content, status_code=resp.status_code, headers=out_headers)
        except SourdoughError as exc:
            return error_response(exc)

    async def _send(
        self, method: str, url: str, headers: dict[str, str], content: bytes
    ) -> httpx.Response:
        if self._http is not None:
            return await self._http.request(method, url, headers=headers, content=content)
        async with httpx.AsyncClient(timeout=120.0) as client:
            return await client.request(method, url, headers=headers, content=content)
