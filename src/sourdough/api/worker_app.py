"""Dedicated internal Worker Plane FastAPI app: `/mcp`, `/llm-proxy`, and `/git` ONLY."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from sourdough.api.auth import extract_bearer_token
from sourdough.company.mcp_tools import handle_mcp_jsonrpc
from sourdough.company.verification_gate import (
    authorize_git_http_request,
    handle_git_http_request,
)
from sourdough.domain.errors import SourdoughError, ValidationError
from sourdough.platform.git_http import MAX_GIT_HTTP_BODY_BYTES, extract_git_auth_token

if TYPE_CHECKING:
    from sourdough.company.runtime import CompanyRuntime


def _extract_proxy_token(request: Request) -> str:
    auth_hdr = request.headers.get("authorization")
    if auth_hdr:
        return extract_bearer_token(auth_hdr)
    for hdr_name in ("x-api-key", "x-goog-api-key"):
        val = request.headers.get(hdr_name)
        if val and val.strip():
            return val.strip()
    return extract_bearer_token(None)


async def _read_bounded_body(request: Request) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_GIT_HTTP_BODY_BYTES:
            raise ValidationError("git_payload_too_large", "Git HTTP payload exceeds 64 MiB.")
        chunks.append(chunk)
    return b"".join(chunks)


def create_worker_app(rt: CompanyRuntime) -> FastAPI:
    """Construct isolated Worker Plane app serving `/mcp`, `/llm-proxy`, and `/git`."""
    app = FastAPI(title="Sourdough Worker Plane", docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(SourdoughError)
    async def _handle_sourdough_error(_request: Request, exc: SourdoughError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_envelope())

    @app.post("/mcp")
    async def _mcp_endpoint(request: Request) -> Response:
        bearer = extract_bearer_token(request.headers.get("authorization"))
        raw = await request.body()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("invalid_json", f"Invalid JSON-RPC payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValidationError("invalid_jsonrpc", "JSON-RPC body must be a JSON object.")
        result = await handle_mcp_jsonrpc(rt, bearer_token=bearer, payload=parsed)
        if result is None:
            return Response(status_code=202)
        return JSONResponse(status_code=200, content=result)

    @app.post("/llm-proxy/{provider}/{inference_path:path}")
    async def _llm_proxy_endpoint(provider: str, inference_path: str, request: Request) -> Response:
        token = _extract_proxy_token(request)
        body = await request.body()
        streamed = await rt.llm_proxy.forward_stream(
            bearer_token=token,
            provider=provider,
            inference_path=inference_path,
            body_bytes=body,
            extra_headers=dict(request.headers),
            query_string=request.url.query,
            raise_on_stream_error=False,
        )
        return StreamingResponse(
            streamed.body_iter,
            status_code=streamed.status_code,
            media_type=streamed.content_type,
        )

    @app.get("/git/{workspace_slug}.git/info/refs")
    async def _git_info_refs(workspace_slug: str, request: Request) -> Response:
        payload, media = await handle_git_http_request(
            rt,
            bearer_token=extract_git_auth_token(request.headers.get("authorization")),
            workspace_slug=workspace_slug,
            service=request.query_params.get("service", ""),
            advertise=True,
        )
        return Response(content=payload, media_type=media, headers={"Cache-Control": "no-cache"})

    @app.post("/git/{workspace_slug}.git/{service}")
    async def _git_rpc(workspace_slug: str, service: str, request: Request) -> Response:
        token = extract_git_auth_token(request.headers.get("authorization"))
        authorize_git_http_request(
            rt, bearer_token=token, workspace_slug=workspace_slug, service=service
        )
        payload, media = await handle_git_http_request(
            rt,
            bearer_token=token,
            workspace_slug=workspace_slug,
            service=service,
            advertise=False,
            raw_body=await _read_bounded_body(request),
            content_encoding=request.headers.get("content-encoding"),
        )
        return Response(content=payload, media_type=media, headers={"Cache-Control": "no-cache"})

    return app
