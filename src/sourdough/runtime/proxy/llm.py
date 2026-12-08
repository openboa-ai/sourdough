"""Transparent per-provider LLM Proxy with Plane 1 OAuth refresh lock, SSE streaming & usage."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

import httpx
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from sourdough.foundation.contracts.proxy import (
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
    llm_transport_error_response,
    shift_turn_limit_response,
)
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry

_BoundedUsageCapture = BoundedUsageCapture
_StreamRequest = StreamRequest


class LlmProxyService:
    """Transparent Plane 1 LLM Proxy normalizing auth headers and serializing OAuth refreshes."""

    def __init__(
        self,
        *,
        endpoints: Mapping[str, ProviderEndpoint],
        secret_store: SecretStore,
        usage_sink: UsageSink | None = None,
        http_client: httpx.AsyncClient | None = None,
        oauth_refresher: Callable[[str], Awaitable[str]] | LlmCredentialManager | None = None,
        endpoint_resolver: Callable[..., ProviderEndpoint | None] | None = None,
    ) -> None:
        self._endpoints = dict(endpoints)
        self._endpoint_resolver = endpoint_resolver
        self._resolver_has_profile = resolver_accepts_profile(endpoint_resolver)
        self._secrets = secret_store
        self._http = http_client
        if isinstance(oauth_refresher, LlmCredentialManager):
            self._cred_mgr: LlmCredentialManager | None = oauth_refresher
        elif oauth_refresher is not None:
            self._cred_mgr = LlmCredentialManager(
                secret_store, refreshers=(CallbackOAuthRefresher(oauth_refresher),)
            )
        else:
            self._cred_mgr = None
        self._max_requests_per_shift: int | Callable[[], int] = 0
        self._tracker = ShiftUsageTracker(usage_sink=usage_sink)

    def set_credential_manager(self, manager: LlmCredentialManager | None) -> None:
        """Attach or replace the Plane 1 single-flight LlmCredentialManager."""
        self._cred_mgr = manager

    def set_max_requests_per_shift(self, limit: int | Callable[[], int]) -> None:
        """Configure operational per-shift LLM request ceiling (`0` disables, ADR-37.3)."""
        self._max_requests_per_shift = limit

    def set_on_turn_usage(
        self, callback: Callable[[str, str, str, int, int], object] | None
    ) -> None:
        """Attach an optional live progress observer fired on each recorded LLM turn."""
        self._tracker.set_on_turn_usage(callback)

    def _effective_turn_limit(self, principal: ShiftPrincipal) -> int:
        base = (
            max(0, int(self._max_requests_per_shift()))
            if callable(self._max_requests_per_shift)
            else max(0, int(self._max_requests_per_shift))
        )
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
        """Return non-destructive usage snapshot for ShiftReceipt assembly."""
        return self._tracker.snapshot_shift(shift_id)

    def flush_shift_usage(self, shift_id: str) -> list[UsageRecordInput]:
        """Flush accumulated token totals for one settled shift into UsageSink."""
        return self._tracker.flush_shift(shift_id)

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
        capture = BoundedUsageCapture()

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
        async def _bounded_fetch(cli: httpx.AsyncClient) -> httpx.Response:
            async with cli.stream(method, url, headers=headers, content=content) as r:
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    if (rem := MAX_LLM_BODY_BYTES - len(buf)) <= 0:
                        break
                    buf.extend(chunk[:rem])
                hdrs = {
                    k: v
                    for k, v in r.headers.items()
                    if k.lower() not in {"content-encoding", "content-length"}
                }
                return httpx.Response(r.status_code, headers=hdrs, content=bytes(buf))

        if self._http is not None:
            return await _bounded_fetch(self._http)
        async with httpx.AsyncClient(timeout=180.0) as client:
            return await _bounded_fetch(client)


__all__ = ["LlmProxyService", "ProviderEndpoint"]
