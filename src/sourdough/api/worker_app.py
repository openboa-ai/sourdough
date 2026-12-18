"""Dedicated internal Worker Plane FastAPI app: `/mcp`, `/llm-proxy`, and `/git` ONLY."""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING, Final

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from sourdough.api.auth import extract_bearer_token
from sourdough.company.mcp_tools import handle_mcp_jsonrpc
from sourdough.company.verification_gate import (
    authorize_git_http_request,
    handle_git_http_request,
)
from sourdough.domain.errors import RateLimitError, SourdoughError, ValidationError
from sourdough.platform.git_http import MAX_GIT_HTTP_BODY_BYTES, extract_git_auth_token

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sourdough.company.runtime import CompanyRuntime

MAX_CONCURRENT_GIT_RPCS_GLOBAL: Final[int] = 8
MAX_CONCURRENT_GIT_RPCS_PER_RUN: Final[int] = 2
MAX_GIT_READS_PER_RUN: Final[int] = 120
MAX_GIT_WRITES_PER_RUN: Final[int] = 50


class _GitRpcLimiter:
    """Per-app concurrency and per-run read/write limiter for Worker Plane Git Smart-HTTP."""

    def __init__(
        self,
        *,
        max_global: int = MAX_CONCURRENT_GIT_RPCS_GLOBAL,
        max_per_run: int = MAX_CONCURRENT_GIT_RPCS_PER_RUN,
        max_reads_per_run: int = MAX_GIT_READS_PER_RUN,
        max_writes_per_run: int = MAX_GIT_WRITES_PER_RUN,
    ) -> None:
        self._max_global = max_global
        self._max_per_run = max_per_run
        self._max_reads_per_run = max_reads_per_run
        self._max_writes_per_run = max_writes_per_run
        self._active_global = 0
        self._active_by_run: dict[str, int] = {}
        self._reads_by_run: dict[str, int] = {}
        self._writes_by_run: dict[str, int] = {}

    def _charge_counter(
        self, counter: dict[str, int], run_id: str, *, limit: int, code: str, message: str
    ) -> None:
        used = counter.get(run_id, 0)
        if used >= limit:
            raise RateLimitError(code, message)
        if len(counter) > 512 and run_id not in counter:
            for stale_id in [rid for rid in counter if rid not in self._active_by_run]:
                del counter[stale_id]
        counter[run_id] = used + 1

    @contextlib.contextmanager
    def slot(self, run_id: str, *, is_write: bool) -> Iterator[None]:
        if self._active_global >= self._max_global:
            raise RateLimitError(
                "git_concurrency_limit", "Too many concurrent Git requests on Worker Plane."
            )
        run_active = self._active_by_run.get(run_id, 0)
        if run_active >= self._max_per_run:
            raise RateLimitError(
                "git_run_concurrency_limit", "Too many concurrent Git requests for this run."
            )
        if is_write:
            self._charge_counter(
                self._writes_by_run,
                run_id,
                limit=self._max_writes_per_run,
                code="git_write_limit_exceeded",
                message="Per-run Git Smart-HTTP write limit exceeded.",
            )
        else:
            self._charge_counter(
                self._reads_by_run,
                run_id,
                limit=self._max_reads_per_run,
                code="git_read_limit_exceeded",
                message="Per-run Git Smart-HTTP read limit exceeded.",
            )
        self._active_global += 1
        self._active_by_run[run_id] = run_active + 1
        try:
            yield
        finally:
            self._active_global = max(0, self._active_global - 1)
            rem = self._active_by_run.get(run_id, 1) - 1
            if rem <= 0:
                self._active_by_run.pop(run_id, None)
            else:
                self._active_by_run[run_id] = rem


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


def create_worker_app(
    rt: CompanyRuntime,
    *,
    max_git_global: int = MAX_CONCURRENT_GIT_RPCS_GLOBAL,
    max_git_per_run: int = MAX_CONCURRENT_GIT_RPCS_PER_RUN,
    max_git_reads_per_run: int = MAX_GIT_READS_PER_RUN,
    max_git_writes_per_run: int = MAX_GIT_WRITES_PER_RUN,
) -> FastAPI:
    """Construct isolated Worker Plane app serving `/mcp`, `/llm-proxy`, and `/git`."""
    app = FastAPI(title="Sourdough Worker Plane", docs_url=None, redoc_url=None, openapi_url=None)
    git_limiter = _GitRpcLimiter(
        max_global=max_git_global,
        max_per_run=max_git_per_run,
        max_reads_per_run=max_git_reads_per_run,
        max_writes_per_run=max_git_writes_per_run,
    )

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
        token = extract_git_auth_token(request.headers.get("authorization"))
        service = request.query_params.get("service", "")
        ctx, _, _ = authorize_git_http_request(
            rt, bearer_token=token, workspace_slug=workspace_slug, service=service
        )
        with git_limiter.slot(ctx.run_id, is_write=False):
            payload, media = await handle_git_http_request(
                rt,
                bearer_token=token,
                workspace_slug=workspace_slug,
                service=service,
                advertise=True,
            )
        return Response(content=payload, media_type=media, headers={"Cache-Control": "no-cache"})

    @app.post("/git/{workspace_slug}.git/{service}")
    async def _git_rpc(workspace_slug: str, service: str, request: Request) -> Response:
        token = extract_git_auth_token(request.headers.get("authorization"))
        is_write = service == "git-receive-pack"
        ctx, _, _ = authorize_git_http_request(
            rt,
            bearer_token=token,
            workspace_slug=workspace_slug,
            service=service,
        )
        with git_limiter.slot(ctx.run_id, is_write=is_write):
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
