"""Dedicated internal Worker Plane FastAPI app: strictly `/mcp` and `/llm-proxy` ONLY."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from sourdough.api.auth import extract_bearer_token
from sourdough.company.mcp_tools import handle_mcp_jsonrpc
from sourdough.domain.errors import SourdoughError, ValidationError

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


def create_worker_app(rt: CompanyRuntime) -> FastAPI:
    """Construct isolated Worker Plane app serving strictly `/mcp` and `/llm-proxy`."""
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

    return app
