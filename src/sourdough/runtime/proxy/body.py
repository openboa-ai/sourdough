"""Bounded streaming HTTP body readers and RFC 9457 Starlette exception handlers."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from typing import Any

from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from sourdough.foundation.errors import (
    ErrorCode,
    NotFoundError,
    SourdoughError,
    ValidationFailedError,
)
from sourdough.foundation.telemetry import current_trace_id, get_logger

_log = get_logger("sourdough.runtime.proxy.body")

MAX_ADMIN_JSON_BYTES = 2 * 1024 * 1024
MAX_BOOTSTRAP_BODY_BYTES = 8 * 1024 * 1024
MAX_WEBHOOK_BODY_BYTES = 2 * 1024 * 1024
MAX_GIT_BODY_BYTES = 64 * 1024 * 1024
MAX_LLM_BODY_BYTES = 16 * 1024 * 1024


async def read_bounded_body(
    request: Request,
    *,
    max_bytes: int,
    label: str = "Request body",
) -> bytes:
    """Stream request body chunks with fast Content-Length pre-check and hard byte cap."""
    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        try:
            declared = int(raw_len.strip())
        except ValueError:
            raise ValidationFailedError(f"Invalid Content-Length header on {label}.") from None
        if declared < 0:
            raise ValidationFailedError(f"Invalid Content-Length header on {label}.")
        if declared > max_bytes:
            raise ValidationFailedError(f"{label} exceeds {max_bytes} byte limit.")
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise ValidationFailedError(f"{label} exceeds {max_bytes} byte limit.")
        buf.extend(chunk)
    return bytes(buf)


async def read_json_object(
    request: Request,
    *,
    max_bytes: int = MAX_ADMIN_JSON_BYTES,
    allow_empty: bool = False,
    label: str = "Request body",
) -> dict[str, Any]:
    """Read and parse a bounded JSON object request body, failing closed with 422."""
    raw = await read_bounded_body(request, max_bytes=max_bytes, label=label)
    if allow_empty and not raw.strip():
        return {}
    try:
        parsed: Any = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        raise ValidationFailedError("Invalid JSON body.") from None
    if not isinstance(parsed, dict):
        raise ValidationFailedError(f"{label} must be a JSON object.")
    return parsed


def _to_json_value(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_json_value(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _to_json_value(v) for k, v in value.items()}
    if isinstance(value, tuple | list):
        return [_to_json_value(item) for item in value]
    return value


def dataclass_to_json_response(payload: Any, *, status_code: int = 200) -> JSONResponse:
    """Serialize a frozen admin DTO (or mapping) cleanly into a JSONResponse (REQ-REF-13)."""
    return JSONResponse(_to_json_value(payload), status_code=status_code)


def problem_json(exc: SourdoughError, request: Request) -> JSONResponse:
    """Serialize a SourdoughError as RFC 9457 application/problem+json."""
    return JSONResponse(
        exc.to_problem_details(instance=str(request.url.path), trace_id=current_trace_id()),
        status_code=exc.status_code,
        media_type="application/problem+json",
    )


def _http_exception_response(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    if exc.status_code == 404:
        return problem_json(NotFoundError(str(exc.detail or "Not found.")), request)
    code = ErrorCode.VALIDATION_ERROR if exc.status_code < 500 else ErrorCode.PRECONDITION_FAILED
    payload = {
        "type": f"urn:sourdough:http:{exc.status_code}",
        "title": str(exc.detail or f"HTTP {exc.status_code}"),
        "status": exc.status_code,
        "detail": str(exc.detail or f"HTTP {exc.status_code}"),
        "code": code.value,
        "retryable": False,
        "instance": str(request.url.path),
        "trace_id": current_trace_id(),
    }
    return JSONResponse(
        payload,
        status_code=exc.status_code,
        media_type="application/problem+json",
        headers=dict(exc.headers) if exc.headers else None,
    )


def build_problem_exception_handlers() -> dict[Any, Any]:
    """Return Starlette exception_handlers producing RFC 9457 responses on 404/405/500."""

    async def _handle_sourdough(request: Request, exc: SourdoughError) -> JSONResponse:
        return problem_json(exc, request)

    async def _handle_http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _http_exception_response(request, exc)

    async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        _log.error(
            "http_unhandled_exception",
            path=str(request.url.path),
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return JSONResponse(
            {
                "type": "urn:sourdough:http:500",
                "title": "Internal Server Error",
                "status": 500,
                "detail": "Internal server error.",
                "code": "internal_error",
                "retryable": False,
                "instance": str(request.url.path),
                "trace_id": current_trace_id(),
            },
            status_code=500,
            media_type="application/problem+json",
        )

    return {
        SourdoughError: _handle_sourdough,
        StarletteHTTPException: _handle_http,
        Exception: _handle_unexpected,
    }
