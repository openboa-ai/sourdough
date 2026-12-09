"""Transparent per-provider LLM Proxy with Plane 1 OAuth refresh lock, SSE streaming & usage."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TypedDict, Unpack

import httpx
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from sourdough.foundation.contracts.proxy import (
    BudgetGuard,
    PauseGuard,
    ShiftPrincipal,
    UsageRecordInput,
    UsageSink,
)
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.errors import NotFoundError, SourdoughError
from sourdough.runtime.proxy.actions import authenticate_shift, error_response
from sourdough.runtime.proxy.body import MAX_LLM_BODY_BYTES, read_bounded_body
from sourdough.runtime.proxy.llm_auth import CallbackOAuthRefresher, LlmCredentialManager
from sourdough.runtime.proxy.llm_codec import (
    HOP_BY_HOP_HEADERS as _HOP_BY_HOP,
)
from sourdough.runtime.proxy.llm_codec import (
    ProviderEndpoint,
    StreamRequest,
    build_base_upstream_headers,
    normalize_upstream_body,
    parse_credential_headers,
    resolver_accepts_profile,
)
from sourdough.runtime.proxy.llm_usage import (
    BoundedUsageCapture,
    ShiftUsageTracker,
    bounded_http_send,
    budget_exceeded_response,
    llm_transport_error_response,
    shift_turn_limit_response,
)
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry

_BoundedUsageCapture = BoundedUsageCapture
_StreamRequest = StreamRequest


@dataclass(frozen=True, slots=True)
class LlmProxyOptions:
    """Optional turn-limit, budget-guard, usage-tracker & observer hooks for LlmProxyService."""

    max_requests_per_shift: int | Callable[[], int] = 0
    budget_guard: BudgetGuard | None = None
    on_turn_usage: Callable[[str, str, str, int, int], object] | None = None
    usage_tracker: ShiftUsageTracker | None = None


class LlmProxyInitOptions(TypedDict, total=False):
    """Optional dependency overrides accepted by LlmProxyService.__init__."""

    usage_sink: UsageSink | None
    http_client: httpx.AsyncClient | None
    oauth_refresher: Callable[[str], Awaitable[str]] | LlmCredentialManager | None
    endpoint_resolver: Callable[..., ProviderEndpoint | None] | None
    options: LlmProxyOptions | None


class LlmProxyService:
    """Transparent Plane 1 LLM Proxy normalizing auth headers and serializing OAuth refreshes."""

    def __init__(
        self,
        *,
        endpoints: Mapping[str, ProviderEndpoint],
        secret_store: SecretStore,
        **kwargs: Unpack[LlmProxyInitOptions],
    ) -> None:
        usage_sink = kwargs.get("usage_sink")
        http_client = kwargs.get("http_client")
        oauth_refresher = kwargs.get("oauth_refresher")
        endpoint_resolver = kwargs.get("endpoint_resolver")
        opts = kwargs.get("options") or LlmProxyOptions()
        self._endpoints = dict(endpoints)
        self._endpoint_resolver = endpoint_resolver
        self._resolver_has_profile = resolver_accepts_profile(endpoint_resolver)
        self._secrets = secret_store
        self._usage_sink = usage_sink
        self._http = http_client
        if isinstance(oauth_refresher, LlmCredentialManager):
            self._cred_mgr: LlmCredentialManager | None = oauth_refresher
        elif oauth_refresher is not None:
            self._cred_mgr = LlmCredentialManager(
                secret_store, refreshers=(CallbackOAuthRefresher(oauth_refresher),)
            )
        else:
            self._cred_mgr = None
        self._max_requests_per_shift: int | Callable[[], int] = opts.max_requests_per_shift
        self._tracker = opts.usage_tracker or ShiftUsageTracker(
            usage_sink=usage_sink, on_turn_usage=opts.on_turn_usage
        )
        self._budget_guard: BudgetGuard | None = opts.budget_guard

    def snapshot_all_usage(self) -> tuple[UsageRecordInput, ...]:
        return self._tracker.snapshot_all()

    def _effective_turn_limit(self, principal: ShiftPrincipal) -> int:
        raw = (
            self._max_requests_per_shift()
            if callable(self._max_requests_per_shift)
            else self._max_requests_per_shift
        )
        base = max(0, int(raw))
        if principal.max_llm_requests > 0:
            return min(base, principal.max_llm_requests) if base > 0 else principal.max_llm_requests
        return base

    def _resolve_endpoint(self, provider: str, *, profile_ref: str = "") -> ProviderEndpoint | None:
        if self._endpoint_resolver is not None:
            resolved = (
                self._endpoint_resolver(provider, profile_ref=profile_ref)
                if self._resolver_has_profile
                else self._endpoint_resolver(provider)
            )
            if resolved is not None:
                return resolved
        return self._endpoints.get(provider)

    async def _resolve_credential(
        self, endpoint: ProviderEndpoint, *, force_refresh: bool, failed_secret: str | None = None
    ) -> str | None:
        if self._cred_mgr is not None:
            if force_refresh:
                return await self._cred_mgr.refresh_after_401(
                    endpoint, failed_secret=failed_secret or ""
                )
            return await self._cred_mgr.resolve_credential(endpoint)
        return None if force_refresh else self._secrets.resolve_secret(endpoint.secret_ref).reveal()

    def snapshot_shift_usage(self, shift_id: str) -> tuple[UsageRecordInput, ...]:
        return self._tracker.snapshot_shift(shift_id)

    def flush_shift_usage(self, shift_id: str) -> list[UsageRecordInput]:
        return self._tracker.flush_shift(shift_id, usage_sink=self._usage_sink)

    async def _open_stream(
        self, client: httpx.AsyncClient, req_spec: _StreamRequest
    ) -> httpx.Response:
        req = client.build_request(
            req_spec.method, req_spec.url, headers=req_spec.headers, content=req_spec.content
        )
        resp = await client.send(req, stream=True)
        if resp.status_code != 401 or self._cred_mgr is None:
            return resp
        try:
            refreshed = await self._resolve_credential(
                req_spec.endpoint, force_refresh=True, failed_secret=req_spec.initial_cred
            )
        except BaseException:
            await resp.aclose()
            raise
        if refreshed is None:
            return resp
        await resp.aclose()
        retry_headers = dict(
            req_spec.base_headers if req_spec.base_headers is not None else req_spec.headers
        )
        retry_headers.update(parse_credential_headers(req_spec.endpoint, refreshed))
        retry_req = client.build_request(
            req_spec.method, req_spec.url, headers=retry_headers, content=req_spec.content
        )
        return await client.send(retry_req, stream=True)

    async def _stream_live_response(self, req_spec: _StreamRequest) -> Response:
        owns_client = self._http is None
        client = self._http or httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=30.0))
        try:
            resp = await self._open_stream(client, req_spec)
        except BaseException:
            if owns_client:
                await client.aclose()
            raise
        out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP_BY_HOP}
        media_type = resp.headers.get("content-type") or "text/event-stream"
        capture = _BoundedUsageCapture()

        async def _iter() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_bytes():
                    capture.feed(chunk)
                    yield chunk
            finally:
                try:
                    if resp.status_code < 400:
                        self._tracker.record_turn(
                            agent_id=req_spec.agent_id,
                            shift_id=req_spec.shift_id,
                            endpoint=req_spec.endpoint,
                            body=capture.snapshot(),
                            router_reason=req_spec.router_reason,
                        )
                finally:
                    try:
                        await resp.aclose()
                    finally:
                        if owns_client:
                            await client.aclose()

        return StreamingResponse(
            _iter(), status_code=resp.status_code, headers=out_headers, media_type=media_type
        )

    async def _forward_buffered(self, req_spec: _StreamRequest) -> Response:
        resp = await self._send(req_spec.method, req_spec.url, req_spec.headers, req_spec.content)
        if resp.status_code == 401 and self._cred_mgr is not None:
            refreshed = await self._resolve_credential(
                req_spec.endpoint, force_refresh=True, failed_secret=req_spec.initial_cred
            )
            if refreshed is not None:
                headers = dict(
                    req_spec.base_headers if req_spec.base_headers is not None else req_spec.headers
                )
                headers.update(parse_credential_headers(req_spec.endpoint, refreshed))
                resp = await self._send(req_spec.method, req_spec.url, headers, req_spec.content)
        if resp.status_code < 400:
            self._tracker.record_turn(
                agent_id=req_spec.agent_id,
                shift_id=req_spec.shift_id,
                endpoint=req_spec.endpoint,
                body=resp.content,
                router_reason=req_spec.router_reason,
            )
        out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP_BY_HOP}
        return Response(content=resp.content, status_code=resp.status_code, headers=out_headers)

    async def handle_proxy_request(
        self, request: Request, *, tokens: ShiftTokenRegistry, pause_guard: PauseGuard | None
    ) -> Response:
        try:
            principal = authenticate_shift(request, tokens, pause_guard)
            provider = str(request.path_params["provider"])
            endpoint = self._resolve_endpoint(provider, profile_ref=principal.profile_ref)
            if endpoint is None:
                raise NotFoundError(f"LLM proxy provider '{provider}' is not configured.")
            if self._budget_guard is not None:
                verdict = await self._budget_guard.check_turn(
                    principal.agent_id, inflight_usage=self._tracker.snapshot_all()
                )
                if not verdict.allowed:
                    return budget_exceeded_response(verdict)
            limit = self._effective_turn_limit(principal)
            if not self._tracker.acquire_turn(principal.shift_id, max_requests=limit):
                return shift_turn_limit_response(shift_id=principal.shift_id, limit=limit)
            subpath = str(request.path_params.get("path", "")).lstrip("/")
            query = f"?{request.url.query}" if request.url.query else ""
            upstream_url = f"{endpoint.upstream_base_url.rstrip('/')}/{subpath}{query}"
            raw_in = await read_bounded_body(
                request, max_bytes=MAX_LLM_BODY_BYTES, label="LLM request body"
            )
            raw_body = normalize_upstream_body(endpoint, raw_in)
            base_headers = build_base_upstream_headers(request.headers)
            cred = await self._resolve_credential(endpoint, force_refresh=False) or ""
            headers = dict(base_headers)
            headers.update(parse_credential_headers(endpoint, cred))
            spec = _StreamRequest(
                method=request.method,
                url=upstream_url,
                headers=headers,
                content=raw_body,
                agent_id=principal.agent_id,
                shift_id=principal.shift_id,
                endpoint=endpoint,
                base_headers=base_headers,
                initial_cred=cred,
                router_reason=principal.router_reason,
            )
            if "text/event-stream" in request.headers.get("accept", "").lower():
                return await self._stream_live_response(spec)
            return await self._forward_buffered(spec)
        except SourdoughError as exc:
            return error_response(exc)
        except httpx.TimeoutException as exc:
            return llm_transport_error_response(
                status_code=504,
                code="gateway_timeout",
                message=f"Upstream LLM request timed out: {exc}",
            )
        except httpx.RequestError as exc:
            return llm_transport_error_response(
                status_code=502,
                code="bad_gateway",
                message=f"Upstream LLM transport error: {exc}",
            )

    async def _send(
        self, method: str, url: str, headers: dict[str, str], content: bytes
    ) -> httpx.Response:
        return await bounded_http_send(
            self._http, method=method, url=url, headers=headers, content=content
        )


__all__ = ["LlmProxyOptions", "LlmProxyService", "ProviderEndpoint"]
