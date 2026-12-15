"""Shared L3 HTTP helpers: bounded body, finite JSON, auth tokens, SSE `EventHub`, parsers."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
import threading
import urllib.parse
from typing import TYPE_CHECKING, Final

from fastapi.responses import JSONResponse
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from sourdough.company.validators import scrub_json_value
from sourdough.domain.errors import (
    AuthError,
    PayloadTooLargeError,
    SourdoughError,
    ValidationError,
    format_pydantic_errors,
)
from sourdough.platform.host_files import (
    MAX_LOG_OFFSET,
    MAX_LOG_READ_BYTES,
    SESSION_ID_RE,
    ensure_host_token,
    read_host_token,
    read_session_log_file,
)

if TYPE_CHECKING:
    from fastapi import FastAPI, Request

    from sourdough.company.company import CompanyService
    from sourdough.platform.secrets import SecretScrubber

MAX_CONTROL_BODY_BYTES: Final[int] = 4 * 1024 * 1024
MAX_JSON_DEPTH: Final[int] = 64
MAX_PAGINATION_OFFSET: Final[int] = 100_000
MAX_SSE_SUBSCRIBERS: Final[int] = 64
SSE_QUEUE_SIZE: Final[int] = 256
HEX_40_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}\Z")
_SSE_EVENT_CLEAN_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._:-]+")
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"localhost", "127.0.0.1", "::1"})


def _reject_non_finite(token: str) -> object:
    raise ValueError(f"Non-finite JSON constant rejected: {token!r}")


def _parse_finite_float(raw: str) -> float:
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"Non-finite float literal rejected: {raw!r}")
    return val


def _has_unsafe_header_chars(raw: str) -> bool:
    return any(ord(c) < 32 or ord(c) >= 127 or c.isspace() for c in raw)


def check_json_depth(value: object, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Iteratively reject JSON payloads nested deeper than `max_depth`."""
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        cur, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"JSON nesting depth exceeds {max_depth}.")
        if isinstance(cur, dict):
            stack.extend((v, depth + 1) for v in cur.values())
        elif isinstance(cur, list):
            stack.extend((item, depth + 1) for item in cur)


async def read_bounded_body(request: Request, *, max_bytes: int) -> bytes:
    """Stream request body enforcing a hard byte ceiling before buffering into RAM."""
    cl_vals = request.headers.getlist("content-length")
    if len(cl_vals) > 1:
        raise ValidationError(
            "invalid_content_length", "Duplicate Content-Length headers rejected.", http_status=400
        )
    if cl_vals:
        raw_len = cl_vals[0].strip()
        if not raw_len or not raw_len.isascii() or not raw_len.isdigit():
            raise ValidationError(
                "invalid_content_length", "Invalid Content-Length header.", http_status=400
            )
        if len(raw_len) > 18 or int(raw_len) > max_bytes:
            raise PayloadTooLargeError(
                "payload_too_large",
                f"Request body exceeds {max_bytes} byte limit.",
            )
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            raise PayloadTooLargeError(
                "payload_too_large",
                f"Request body exceeds {max_bytes} byte limit.",
            )
        buf.extend(chunk)
    return bytes(buf)


async def read_json_obj(request: Request, *, allow_empty: bool = False) -> dict[str, object]:
    """Read a strictly bounded, finite, depth-limited JSON object body."""
    raw = await read_bounded_body(request, max_bytes=MAX_CONTROL_BODY_BYTES)
    if not raw.strip():
        if allow_empty:
            return {}
        raise ValidationError(
            "invalid_json", "Expected non-empty JSON object body.", http_status=400
        )
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_non_finite,
            parse_float=_parse_finite_float,
        )
        check_json_depth(parsed)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ValidationError(
            "invalid_json", f"Invalid finite JSON body: {exc}", http_status=400
        ) from exc
    if not isinstance(parsed, dict):
        raise ValidationError(
            "invalid_json", "Request body must be a JSON object.", http_status=400
        )
    return parsed


async def read_model[T: BaseModel](
    request: Request, model_cls: type[T], *, allow_empty: bool = False
) -> T:
    """Read a bounded, finite, depth-checked JSON object and validate into a Pydantic v2 model."""
    obj = await read_json_obj(request, allow_empty=allow_empty)
    try:
        return model_cls.model_validate(obj)
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_request", f"Invalid request payload: {format_pydantic_errors(exc)}"
        ) from exc


def extract_bearer_token(header_val: str | None) -> str:
    """Parse strict `Authorization: Bearer <token>` header or fail closed with `401`."""
    if not header_val:
        raise AuthError("missing_auth", "Authorization Bearer token is required.")
    parts = header_val.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise AuthError("invalid_auth", "Expected Authorization: Bearer <token>.")
    return parts[1].strip()


def scrubbed_error_response(exc: SourdoughError, scrubber: SecretScrubber | None) -> JSONResponse:
    """Build canonical scrubbed JSON error response with security headers."""
    env = exc.to_envelope()
    if scrubber is not None:
        safe = scrub_json_value(scrubber, env)
        if isinstance(safe, dict):
            env = safe
    resp = JSONResponse(status_code=exc.http_status, content=env)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


def install_canonical_error_handlers(app: FastAPI, scrubber: SecretScrubber | None) -> None:
    """Install canonical scrubbed JSON handlers for `SourdoughError`, HTTP, and 500 errors."""

    @app.exception_handler(SourdoughError)
    async def _on_sd_err(_req: Request, exc: SourdoughError) -> JSONResponse:
        return scrubbed_error_response(exc, scrubber)

    @app.exception_handler(StarletteHTTPException)
    async def _on_http_err(_req: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = (
            "not_found"
            if exc.status_code == 404
            else ("method_not_allowed" if exc.status_code == 405 else f"http_{exc.status_code}")
        )
        msg = str(exc.detail) if exc.detail else code
        return scrubbed_error_response(
            SourdoughError(code, msg, http_status=exc.status_code), scrubber
        )

    @app.exception_handler(Exception)
    async def _on_unexpected(_req: Request, _exc: Exception) -> JSONResponse:
        return scrubbed_error_response(
            SourdoughError("internal_error", "Internal server error.", http_status=500), scrubber
        )


def is_loopback_host(host_header: str | None) -> bool:
    """Return True strictly for `localhost`, `127.0.0.1`, or `[::1]` (optional valid port)."""
    if not host_header:
        return False
    raw = host_header.strip().lower()
    if not raw or _has_unsafe_header_chars(raw) or raw.endswith(":") or "?" in raw or "#" in raw:
        return False
    try:
        parsed = urllib.parse.urlsplit(f"http://{raw}")
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and port == 0)
    ):
        return False
    return parsed.hostname in _LOOPBACK_HOSTS


def is_loopback_origin(origin_header: str | None) -> bool:
    """Return True if `Origin` is absent or strictly `http(s)://` loopback with no path/userinfo."""
    if origin_header is None:
        return True
    raw = origin_header.strip()
    if not raw or _has_unsafe_header_chars(raw) or "?" in raw or "#" in raw:
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname is None
        or parsed.netloc.endswith(":")
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and port == 0)
    ):
        return False
    return parsed.hostname.lower() in _LOOPBACK_HOSTS


def sanitize_sse_event_name(event_type: str, scrubber: SecretScrubber | None = None) -> str:
    """Scrub and restrict SSE event names to safe single-line ASCII tokens."""
    text = scrubber.scrub_text(event_type) if scrubber is not None else event_type
    cleaned = _SSE_EVENT_CLEAN_RE.sub("_", text).strip("_")
    return cleaned[:64] or "message"


class EventHub:
    """Thread-safe bounded asyncio pub-sub hub for scrubbed Control Plane SSE streams."""

    def __init__(self, *, max_subscribers: int = MAX_SSE_SUBSCRIBERS) -> None:
        """Initialize bounded subscriber registry."""
        self._max_subscribers = max_subscribers
        self._lock = threading.RLock()
        self._closed = False
        self._subs: set[
            tuple[asyncio.AbstractEventLoop, asyncio.Queue[tuple[str, dict[str, object]] | None]]
        ] = set()

    def subscribe(
        self,
    ) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue[tuple[str, dict[str, object]] | None]]:
        """Register one SSE subscriber queue failing closed when cap reached or shutting down."""
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[tuple[str, dict[str, object]] | None] = asyncio.Queue(
            maxsize=SSE_QUEUE_SIZE
        )
        entry = (loop, q)
        with self._lock:
            if self._closed:
                raise SourdoughError(
                    "server_shutting_down", "Server is shutting down.", http_status=503
                )
            if len(self._subs) >= self._max_subscribers:
                raise SourdoughError(
                    "too_many_sse_clients",
                    "Maximum concurrent SSE subscribers reached.",
                    http_status=429,
                )
            self._subs.add(entry)
        return entry

    def unsubscribe(
        self,
        entry: tuple[
            asyncio.AbstractEventLoop, asyncio.Queue[tuple[str, dict[str, object]] | None]
        ],
    ) -> None:
        """Remove one SSE subscriber queue."""
        with self._lock:
            self._subs.discard(entry)

    def close_all(self) -> None:
        """Mark hub closed, drain pending subscriber queues, and terminate streams immediately."""
        with self._lock:
            self._closed = True
            targets = list(self._subs)
        for loop, q in targets:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._close_queue, q)

    def publish(self, event_type: str, payload: dict[str, object]) -> None:
        """Deliver one event thread-safely, dropping oldest item on slow subscribers."""
        safe_ev = sanitize_sse_event_name(event_type)
        with self._lock:
            if self._closed:
                return
            targets = list(self._subs)
        item: tuple[str, dict[str, object]] = (safe_ev, dict(payload))
        for loop, q in targets:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._push_if_open, q, item)

    def _push_if_open(
        self,
        q: asyncio.Queue[tuple[str, dict[str, object]] | None],
        item: tuple[str, dict[str, object]],
    ) -> None:
        if self._closed:
            return
        if q.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                q.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            q.put_nowait(item)

    @staticmethod
    def _close_queue(q: asyncio.Queue[tuple[str, dict[str, object]] | None]) -> None:
        while not q.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                q.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            q.put_nowait(None)


def parse_pagination(request: Request, *, default_limit: int = 100) -> tuple[int, int]:
    """Parse bounded `limit` (`1..1000`) and `offset` (`0..100000`) query params."""
    raw_lim, raw_off = request.query_params.get("limit"), request.query_params.get("offset")
    try:
        lim = int(raw_lim) if raw_lim is not None else default_limit
        off = int(raw_off) if raw_off is not None else 0
    except ValueError as exc:
        raise ValidationError("invalid_pagination", "limit and offset must be integers.") from exc
    if lim < 1 or lim > 1000 or off < 0 or off > MAX_PAGINATION_OFFSET:
        raise ValidationError(
            "invalid_pagination", f"limit must be 1..1000 and offset in 0..{MAX_PAGINATION_OFFSET}."
        )
    return lim, off


def read_session_log_bounded(
    company: CompanyService, *, session_id: str, offset: int, limit: int
) -> dict[str, object]:
    """Validate session existence in DB and read one bounded scrubbed session log chunk."""
    if not SESSION_ID_RE.fullmatch(session_id):
        raise ValidationError("invalid_session_id", f"Invalid session_id: {session_id!r}")
    if offset < 0 or offset > MAX_LOG_OFFSET or limit < 1 or limit > MAX_LOG_READ_BYTES:
        raise ValidationError(
            "invalid_log_range",
            f"offset in 0..{MAX_LOG_OFFSET} and limit in 1..{MAX_LOG_READ_BYTES} required.",
        )
    company.require_session_exists(session_id)
    chunk = read_session_log_file(
        company.db.company_dir,
        company.scrubber,
        session_id=session_id,
        offset=offset,
        limit=limit,
    )
    return {
        "session_id": chunk.session_id,
        "offset": chunk.offset,
        "next_offset": chunk.next_offset,
        "truncated": chunk.truncated,
        "content": chunk.content,
    }


__all__ = (
    "HEX_40_RE",
    "MAX_CONTROL_BODY_BYTES",
    "MAX_JSON_DEPTH",
    "MAX_LOG_OFFSET",
    "MAX_LOG_READ_BYTES",
    "MAX_PAGINATION_OFFSET",
    "MAX_SSE_SUBSCRIBERS",
    "SESSION_ID_RE",
    "SSE_QUEUE_SIZE",
    "EventHub",
    "check_json_depth",
    "ensure_host_token",
    "extract_bearer_token",
    "install_canonical_error_handlers",
    "is_loopback_host",
    "is_loopback_origin",
    "parse_pagination",
    "read_bounded_body",
    "read_host_token",
    "read_json_obj",
    "read_model",
    "read_session_log_bounded",
    "sanitize_sse_event_name",
    "scrubbed_error_response",
)
