"""L3 Worker Plane HTTP listener serving strictly `/mcp` and `/llm-proxy/{provider}/*`."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Final

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.datastructures import MutableHeaders

from sourdough.api.common import (
    extract_bearer_token,
    install_canonical_error_handlers,
    read_bounded_body,
)
from sourdough.domain.errors import AuthError, NotFoundError
from sourdough.platform.llm_proxy import ProxyResult

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from sourdough.company.mcp_tools import McpToolServer
    from sourdough.platform.llm_codec import ProviderName
    from sourdough.platform.llm_proxy import LlmBudgetProxy, ProxyStream
    from sourdough.platform.secrets import SecretScrubber

_MAX_MCP_HTTP_BYTES: Final[int] = 4 * 1024 * 1024
_MAX_LLM_HTTP_BYTES: Final[int] = 10 * 1024 * 1024


class _SecurityHeadersMiddleware:
    """Pure ASGI security-header middleware that preserves streaming aborts and errors."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def _send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("Cache-Control", "no-store")
                headers.setdefault("X-Content-Type-Options", "nosniff")
            await send(message)

        await self._app(scope, receive, _send)


class _ProxyStreamingResponse(StreamingResponse):
    """StreamingResponse guaranteeing `ProxyStream.aclose()` and explicit abort on 0ms revoke."""

    def __init__(self, stream: ProxyStream) -> None:
        super().__init__(
            stream.iter_chunks(), status_code=stream.status_code, media_type=stream.content_type
        )
        self._stream = stream

    async def stream_response(self, send: Send) -> None:
        if self._stream.is_revoked():
            raise AuthError("proxy_token_revoked", "LLM proxy token was revoked.")
        try:
            await super().stream_response(send)
        except asyncio.CancelledError as exc:
            if self._stream.is_revoked():
                raise AuthError("proxy_token_revoked", "LLM proxy stream aborted.") from exc
            raise

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._stream.aclose()


def _single_header(request: Request, name: str) -> str | None:
    vals = request.headers.getlist(name)
    if len(vals) > 1:
        raise AuthError("duplicate_auth_header", f"Duplicate {name} header rejected.")
    return vals[0] if vals else None


def _extract_llm_proxy_token(request: Request, provider: ProviderName) -> str:
    auth_hdr = _single_header(request, "authorization")
    if auth_hdr:
        return extract_bearer_token(auth_hdr)
    if provider == "anthropic":
        key = _single_header(request, "x-api-key")
        if key and key.strip():
            return key.strip()
    if provider == "google":
        key = _single_header(request, "x-goog-api-key")
        if key and key.strip():
            return key.strip()
    raise AuthError("missing_proxy_token", "Session LLM proxy token is required.")


def _narrow_provider(raw: str) -> ProviderName:
    if raw == "openai":
        return "openai"
    if raw == "anthropic":
        return "anthropic"
    if raw == "google":
        return "google"
    raise NotFoundError("unknown_provider", f"Unknown LLM proxy provider: {raw!r}")


def build_worker_plane_app(
    *,
    mcp_server: McpToolServer,
    llm_proxy: LlmBudgetProxy | None = None,
    scrubber: SecretScrubber | None = None,
) -> FastAPI:
    """Build isolated Worker Plane ASGI app exposing ONLY `/mcp` and `/llm-proxy/{provider}/*`."""
    app = FastAPI(title="Sourdough Worker Plane", docs_url=None, redoc_url=None, openapi_url=None)
    install_canonical_error_handlers(app, scrubber)
    app.add_middleware(_SecurityHeadersMiddleware)

    @app.post("/mcp")
    async def _post_mcp(request: Request) -> Response:
        token = extract_bearer_token(_single_header(request, "authorization"))
        mcp_server.verify_session_token(token)
        raw = await read_bounded_body(request, max_bytes=_MAX_MCP_HTTP_BYTES)
        status_code, payload = await mcp_server.handle_jsonrpc(bearer_token=token, raw_body=raw)
        if payload is None:
            return Response(status_code=status_code)
        return JSONResponse(status_code=status_code, content=payload)

    @app.post("/llm-proxy/{provider}/{inference_path:path}")
    async def _post_llm_proxy(provider: str, inference_path: str, request: Request) -> Response:
        if llm_proxy is None:
            raise NotFoundError("llm_proxy_disabled", "LLM budget proxy is not enabled.")
        prov = _narrow_provider(provider)
        token = _extract_llm_proxy_token(request, prov)
        llm_proxy.verify_provider_token(bearer_token=token, provider=prov)
        raw = await read_bounded_body(request, max_bytes=_MAX_LLM_HTTP_BYTES)
        raw_path = f"/{inference_path}"
        if request.url.query:
            raw_path = f"{raw_path}?{request.url.query}"
        result = await llm_proxy.open_inference_stream(
            provider=prov,
            raw_path=raw_path,
            bearer_token=token,
            raw_body=raw,
            caller_headers=dict(request.headers),
        )
        if isinstance(result, ProxyResult):
            return Response(
                content=result.body, status_code=result.status_code, media_type=result.content_type
            )
        return _ProxyStreamingResponse(result)

    return app


__all__ = ("build_worker_plane_app",)
