"""L3 Worker Plane HTTP listener serving strictly `/mcp` and `/llm-proxy/{provider}/*`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from sourdough.interface.http_common import (
    extract_bearer_token,
    install_canonical_error_handlers,
    read_bounded_body,
)
from sourdough.kernel.errors import AuthError, NotFoundError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sourdough.boundary.llm_proxy import LlmBudgetProxy, ProviderName
    from sourdough.boundary.secrets import SecretScrubber
    from sourdough.os.mcp_tools import McpToolServer

_MAX_MCP_HTTP_BYTES: Final[int] = 4 * 1024 * 1024
_MAX_LLM_HTTP_BYTES: Final[int] = 10 * 1024 * 1024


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

    @app.middleware("http")
    async def _security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        resp = await call_next(request)
        resp.headers.setdefault("Cache-Control", "no-store")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        return resp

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
        res = await llm_proxy.forward_inference(
            provider=prov,
            raw_path=raw_path,
            bearer_token=token,
            raw_body=raw,
            caller_headers=dict(request.headers),
        )
        return Response(content=res.body, status_code=res.status_code, media_type=res.content_type)

    return app


__all__ = ("build_worker_plane_app",)
