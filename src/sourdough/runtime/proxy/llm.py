"""Transparent per-provider LLM Proxy with Plane 1 OAuth refresh lock, SSE streaming & usage."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass

import httpx
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from sourdough.foundation.contracts.proxy import PauseGuard, UsageRecordInput, UsageSink
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.state_models import BillingMode
from sourdough.foundation.errors import NotFoundError, SourdoughError
from sourdough.foundation.telemetry import inject_traceparent
from sourdough.runtime.proxy.actions import authenticate_shift, error_response
from sourdough.runtime.proxy.llm_codec import (
    ProviderEndpoint,
    extract_tokens,
    extract_tokens_from_body,
    normalize_upstream_body,
    parse_credential_headers,
)
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry

_extract_tokens = extract_tokens
_normalize_upstream_body = normalize_upstream_body
_parse_credential_headers = parse_credential_headers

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
        "content-encoding",
        "accept-encoding",
        "authorization",
        "x-api-key",
        "x-goog-api-key",
        "chatgpt-account-id",
    }
)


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


@dataclass(frozen=True, slots=True)
class _StreamRequest:
    method: str
    url: str
    headers: dict[str, str]
    content: bytes
    agent_id: str
    shift_id: str
    endpoint: ProviderEndpoint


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
        extracted = extract_tokens_from_body(body)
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

    async def _build_upstream_headers(
        self, request: Request, endpoint: ProviderEndpoint, *, force_refresh: bool
    ) -> dict[str, str]:
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP_BY_HOP}
        headers["Accept-Encoding"] = "identity"
        inject_traceparent(headers)
        cred = await self._resolve_credential(endpoint, force_refresh=force_refresh)
        headers.update(parse_credential_headers(endpoint, cred))
        return headers

    async def _stream_live_response(self, req_spec: _StreamRequest) -> Response:
        client = httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=30.0))
        req = client.build_request(
            req_spec.method, req_spec.url, headers=req_spec.headers, content=req_spec.content
        )
        resp = await client.send(req, stream=True)
        out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP_BY_HOP}
        media_type = resp.headers.get("content-type") or (
            "text/event-stream"
            if "text/event-stream" in req_spec.headers.get("accept", "")
            else None
        )
        chunks: list[bytes] = []

        async def _iter() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_bytes():
                    chunks.append(chunk)
                    yield chunk
            finally:
                if resp.status_code < 400:
                    self._record_turn(
                        agent_id=req_spec.agent_id,
                        shift_id=req_spec.shift_id,
                        endpoint=req_spec.endpoint,
                        body=b"".join(chunks),
                    )
                await resp.aclose()
                await client.aclose()

        return StreamingResponse(
            _iter(),
            status_code=resp.status_code,
            headers=out_headers,
            media_type=media_type,
        )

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
            raw_body = normalize_upstream_body(endpoint, await request.body())
            headers = await self._build_upstream_headers(request, endpoint, force_refresh=False)

            wants_stream = (
                self._http is None
                and self._oauth_refresher is None
                and "text/event-stream" in request.headers.get("accept", "").lower()
            )
            if wants_stream:
                return await self._stream_live_response(
                    _StreamRequest(
                        method=request.method,
                        url=upstream_url,
                        headers=headers,
                        content=raw_body,
                        agent_id=principal.agent_id,
                        shift_id=principal.shift_id,
                        endpoint=endpoint,
                    )
                )

            resp = await self._send(request.method, upstream_url, headers, raw_body)
            if resp.status_code == 401 and self._oauth_refresher is not None:
                headers = await self._build_upstream_headers(request, endpoint, force_refresh=True)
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
        async with httpx.AsyncClient(timeout=180.0) as client:
            return await client.request(method, url, headers=headers, content=content)


__all__ = ["LlmProxyService", "ProviderEndpoint"]
