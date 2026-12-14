"""Shared L3 HTTP helpers: bounded body, finite JSON, auth tokens, SSE `EventHub`, parsers."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import json
import math
import os
import re
import secrets
import stat
import threading
import urllib.parse
from typing import TYPE_CHECKING, Final

from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from sourdough.kernel.errors import (
    AuthError,
    ForbiddenError,
    NotFoundError,
    SourdoughError,
    ValidationError,
)
from sourdough.os.validators import (
    VALID_AGENT_STATUSES,
    VALID_CONNECTOR_KINDS,
    VALID_FINDING_STATUSES,
    VALID_HARNESSES,
    VALID_SECRET_SCOPES,
    VALID_TRIGGER_KINDS,
    scrub_json_value,
)

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Mapping

    from fastapi import FastAPI, Request

    from sourdough.boundary.secrets import SecretScrubber
    from sourdough.kernel.types import (
        AgentStatus,
        ConnectorKind,
        FindingStatus,
        HarnessKind,
        SecretScope,
        TaskMode,
        TriggerKind,
    )
    from sourdough.os.company import CompanyService
    from sourdough.os.proposals import ProposalAction, ReconcileOutcome

MAX_CONTROL_BODY_BYTES: Final[int] = 4 * 1024 * 1024
MAX_JSON_DEPTH: Final[int] = 64
MAX_PAGINATION_OFFSET: Final[int] = 100_000
MAX_LOG_READ_BYTES: Final[int] = 256 * 1024
MAX_LOG_OFFSET: Final[int] = 64 * 1024 * 1024
_LOG_SCRUB_MARGIN: Final[int] = 16_384
_MAX_LOG_SCRUB_MARGIN: Final[int] = 1_048_576
_MAX_INT64: Final[int] = (1 << 63) - 1
_MIN_INT64: Final[int] = -(1 << 63)
MAX_SSE_SUBSCRIBERS: Final[int] = 64
SSE_QUEUE_SIZE: Final[int] = 256
HEX_40_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}\Z")
HEX_40_ANY_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40}\Z")
SESSION_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,80}\Z")
_SSE_EVENT_CLEAN_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._:-]+")
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"localhost", "127.0.0.1", "::1"})
_VALID_RESOLVE_ACTIONS: Final[frozenset[str]] = frozenset(
    {"approve", "steer", "reject", "reconcile"}
)
_VALID_TASK_MODES: Final[frozenset[str]] = frozenset({"standard", "review", "blind_research"})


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
            raise ValidationError(
                "payload_too_large",
                f"Request body exceeds {max_bytes} byte limit.",
                http_status=413,
            )
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            raise ValidationError(
                "payload_too_large",
                f"Request body exceeds {max_bytes} byte limit.",
                http_status=413,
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


def _read_existing_host_token(dir_fd: int) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open("host.token", flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR, errno.EISDIR}:
            raise ForbiddenError(
                "invalid_host_token", "host.token must be a regular file."
            ) from exc
        raise
    owned_fd: int | None = fd
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ForbiddenError(
                "invalid_host_token", "host.token must be an unlinked regular file."
            )
        if (st.st_mode & 0o077) != 0:
            raise ForbiddenError("invalid_host_token", "host.token permissions must be 0600.")
        fh = os.fdopen(fd, "rb")
        owned_fd = None
        with fh:
            raw = fh.read(4096)
    finally:
        if owned_fd is not None:
            with contextlib.suppress(OSError):
                os.close(owned_fd)
    try:
        existing = raw.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise ForbiddenError("invalid_host_token", "host.token is corrupt.") from exc
    if len(existing) < 32 or any(c.isspace() for c in existing):
        raise ForbiddenError("invalid_host_token", "host.token is malformed.")
    return existing


def _mint_host_token_atomic(dir_fd: int) -> str:
    fcntl.flock(dir_fd, fcntl.LOCK_EX)
    try:
        existing = _read_existing_host_token(dir_fd)
        if existing is not None:
            return existing
        token = secrets.token_hex(32)
        tmp_name = f".host.token.{secrets.token_hex(8)}.tmp"
        wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_name, wflags, 0o600, dir_fd=dir_fd)
        owned_fd: int | None = fd
        replaced = False
        try:
            os.fchmod(fd, 0o600)
            fh = os.fdopen(fd, "w", encoding="ascii")
            owned_fd = None
            with fh:
                fh.write(token + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, "host.token", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            replaced = True
            return token
        finally:
            if owned_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(owned_fd)
            if not replaced:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=dir_fd)
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(dir_fd, fcntl.LOCK_UN)


def read_host_token(company_dir: pathlib.Path) -> str:
    """Strictly read existing `0600` `<company_dir>/host.token` without mutating disk."""
    dflags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(str(company_dir), dflags)
    except FileNotFoundError as exc:
        raise NotFoundError(
            "missing_company_dir", f"Company directory not found: {company_dir}"
        ) from exc
    except OSError as exc:
        raise ForbiddenError("invalid_company_dir", "Invalid company directory.") from exc
    try:
        existing = _read_existing_host_token(dir_fd)
        if existing is None:
            raise NotFoundError(
                "missing_host_token",
                f"host.token not found in {company_dir}; start sourdough-server first.",
            )
        return existing
    finally:
        with contextlib.suppress(OSError):
            os.close(dir_fd)


def ensure_host_token(company_dir: pathlib.Path) -> str:
    """Atomically read or mint `0600` `<company_dir>/host.token` refusing symlinks/leaks."""
    company_dir.mkdir(parents=True, exist_ok=True)
    dflags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(str(company_dir), dflags)
    except OSError as exc:
        raise ForbiddenError("invalid_company_dir", "Invalid company directory.") from exc
    try:
        existing = _read_existing_host_token(dir_fd)
        if existing is not None:
            return existing
        return _mint_host_token_atomic(dir_fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(dir_fd)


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
        """Mark hub closed and terminate all active SSE subscriber streams immediately."""
        with self._lock:
            self._closed = True
            targets = list(self._subs)
        for loop, q in targets:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._push_drop_oldest, q, None)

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
                loop.call_soon_threadsafe(self._push_drop_oldest, q, item)

    @staticmethod
    def _push_drop_oldest(
        q: asyncio.Queue[tuple[str, dict[str, object]] | None],
        item: tuple[str, dict[str, object]] | None,
    ) -> None:
        if q.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                q.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            q.put_nowait(item)


def req_str(obj: Mapping[str, object], key: str) -> str:
    """Extract required non-empty string field."""
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValidationError("invalid_field", f"Field {key!r} must be a non-empty string.")
    return val


def opt_str(obj: Mapping[str, object], key: str) -> str | None:
    """Extract optional string field."""
    val = obj.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValidationError("invalid_field", f"Field {key!r} must be a string.")
    return val


def opt_int(obj: Mapping[str, object], key: str) -> int | None:
    """Extract optional int64 field rejecting bools and SQLite overflows."""
    val = obj.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or not (_MIN_INT64 <= val <= _MAX_INT64):
        raise ValidationError("invalid_field", f"Field {key!r} must be a valid 64-bit integer.")
    return val


def opt_bool(obj: Mapping[str, object], key: str) -> bool | None:
    """Extract optional boolean field."""
    val = obj.get(key)
    if val is None:
        return None
    if not isinstance(val, bool):
        raise ValidationError("invalid_field", f"Field {key!r} must be a boolean.")
    return val


def opt_str_list(obj: Mapping[str, object], key: str) -> list[str] | None:
    """Extract optional list of strings."""
    val = obj.get(key)
    if val is None:
        return None
    if isinstance(val, (str, bytes)) or not isinstance(val, list):
        raise ValidationError("invalid_field", f"Field {key!r} must be a list of strings.")
    if not all(isinstance(x, str) for x in val):
        raise ValidationError("invalid_field", f"All entries in {key!r} must be strings.")
    return list(val)


def opt_dict(obj: Mapping[str, object], key: str) -> dict[str, object] | None:
    """Extract optional JSON object field."""
    val = obj.get(key)
    if val is None:
        return None
    if not isinstance(val, dict):
        raise ValidationError("invalid_field", f"Field {key!r} must be a JSON object.")
    return val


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


def narrow_harness(raw: str) -> HarnessKind:
    """Narrow validated harness name into `HarnessKind`."""
    if raw not in VALID_HARNESSES:
        raise ValidationError("invalid_harness", f"Unsupported harness: {raw!r}")
    if raw == "codex":
        return "codex"
    if raw == "claude":
        return "claude"
    return "gemini" if raw == "gemini" else "scripted"


def narrow_agent_status(raw: str) -> AgentStatus:
    """Narrow validated agent status string."""
    if raw not in VALID_AGENT_STATUSES:
        raise ValidationError("invalid_agent_status", f"Invalid agent status: {raw!r}")
    if raw == "active":
        return "active"
    return "paused" if raw == "paused" else "retired"


def narrow_secret_scope(raw: str) -> SecretScope:
    """Narrow validated secret scope string."""
    if raw not in VALID_SECRET_SCOPES:
        raise ValidationError("invalid_secret_scope", f"Invalid secret scope: {raw!r}")
    return "connector" if raw == "connector" else "llm_provider"


def narrow_connector_kind(raw: str) -> ConnectorKind:
    """Narrow validated connector kind string."""
    if raw not in VALID_CONNECTOR_KINDS:
        raise ValidationError("invalid_connector_kind", f"Invalid connector kind: {raw!r}")
    return "http" if raw == "http" else "mcp"


def narrow_trigger_kind(raw: str) -> TriggerKind:
    """Narrow validated trigger kind string."""
    if raw not in VALID_TRIGGER_KINDS:
        raise ValidationError("invalid_trigger", f"Invalid trigger kind: {raw!r}")
    return "cron" if raw == "cron" else "timer"


def narrow_finding_status(raw: str) -> FindingStatus:
    """Narrow validated finding status string."""
    if raw not in VALID_FINDING_STATUSES:
        raise ValidationError("invalid_finding_status", f"Invalid finding status: {raw!r}")
    if raw == "open":
        return "open"
    return "acknowledged" if raw == "acknowledged" else "dismissed"


def narrow_resolve_action(raw: str) -> ProposalAction:
    """Narrow validated proposal resolution action."""
    if raw not in _VALID_RESOLVE_ACTIONS:
        raise ValidationError("invalid_action", f"Unsupported resolution action: {raw!r}")
    if raw == "approve":
        return "approve"
    if raw == "steer":
        return "steer"
    return "reject" if raw == "reject" else "reconcile"


def narrow_reconcile_outcome(raw: str | None) -> ReconcileOutcome | None:
    """Narrow optional reconciliation outcome into `'succeeded' | 'failed' | None`."""
    if raw is None:
        return None
    clean = raw.strip()
    if clean == "succeeded":
        return "succeeded"
    if clean == "failed":
        return "failed"
    raise ValidationError("invalid_reconcile_outcome", f"Invalid reconcile_outcome: {raw!r}")


def narrow_task_mode(raw: str) -> TaskMode:
    """Narrow validated task mode string."""
    if raw not in _VALID_TASK_MODES:
        raise ValidationError("invalid_mode", f"Unsupported task mode: {raw!r}")
    if raw == "review":
        return "review"
    return "blind_research" if raw == "blind_research" else "standard"


def _scrub_windowed_bytes(
    scrubber: SecretScrubber, pre_b: bytes, core_b: bytes, suf_b: bytes
) -> str:
    if not core_b:
        return ""
    scrub_core = scrubber.scrub_bytes(core_b)
    if scrubber.scrub_bytes(pre_b + core_b + suf_b) == (
        scrubber.scrub_bytes(pre_b) + scrub_core + scrubber.scrub_bytes(suf_b)
    ):
        return scrub_core.decode("utf-8", errors="replace")
    # Secret crosses a byte or UTF-8 boundary: fail closed on the entire affected chunk.
    return "[REDACTED]"


def _open_logs_dir_fd(company_dir: pathlib.Path) -> int | None:
    dflags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        root_fd = os.open(str(company_dir), dflags)
    except OSError as exc:
        raise ForbiddenError("invalid_log_path", "Company directory inaccessible.") from exc
    try:
        try:
            return os.open("logs", dflags, dir_fd=root_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ForbiddenError(
                    "invalid_log_path", "Logs directory cannot be symlink."
                ) from exc
            raise
    finally:
        with contextlib.suppress(OSError):
            os.close(root_fd)


def _open_session_log_fd(company_dir: pathlib.Path, session_id: str) -> int | None:
    logs_fd = _open_logs_dir_fd(company_dir)
    if logs_fd is None:
        return None
    fflags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        try:
            return os.open(f"{session_id}.jsonl", fflags, dir_fd=logs_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR, errno.EISDIR}:
                raise ForbiddenError(
                    "invalid_log_path", "Session log must be regular file."
                ) from exc
            raise
    finally:
        with contextlib.suppress(OSError):
            os.close(logs_fd)


def read_session_log_bounded(
    company: CompanyService, *, session_id: str, offset: int, limit: int
) -> dict[str, object]:
    """Read a bounded, symlink/FIFO-safe, boundary-scrubbed chunk of one session log."""
    if not SESSION_ID_RE.fullmatch(session_id):
        raise ValidationError("invalid_session_id", f"Invalid session_id: {session_id!r}")
    if offset < 0 or offset > MAX_LOG_OFFSET or limit < 1 or limit > MAX_LOG_READ_BYTES:
        raise ValidationError(
            "invalid_log_range",
            f"offset in 0..{MAX_LOG_OFFSET} and limit in 1..{MAX_LOG_READ_BYTES} required.",
        )
    with company.db.read_tx() as tx:
        ses = tx.fetchone("SELECT session_id FROM sessions WHERE session_id = ?", (session_id,))
    if ses is None:
        raise NotFoundError("session_not_found", f"Session not found: {session_id}")
    fd = _open_session_log_fd(company.db.company_dir, session_id)
    if fd is None:
        return {
            "session_id": session_id,
            "offset": offset,
            "next_offset": offset,
            "truncated": False,
            "content": "",
        }
    owned_fd: int | None = fd
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ForbiddenError("invalid_log_path", "Session log must be a regular file.")
        size = st.st_size
        max_var = company.scrubber.max_variant_bytes()
        if max_var > _MAX_LOG_SCRUB_MARGIN:
            next_off = min(size, offset + limit)
            return {
                "session_id": session_id,
                "offset": offset,
                "next_offset": next_off,
                "truncated": next_off < size,
                "content": "[REDACTED]" if offset < size else "",
            }
        margin = max(_LOG_SCRUB_MARGIN, max_var + 4)
        win_start = max(0, offset - margin)
        fh = os.fdopen(fd, "rb")
        owned_fd = None
        with fh:
            fh.seek(win_start)
            raw_win = fh.read((offset - win_start) + limit + margin)
    finally:
        if owned_fd is not None:
            with contextlib.suppress(OSError):
                os.close(owned_fd)
    pre_len = max(0, offset - win_start)
    pre_b = raw_win[:pre_len]
    core_b = raw_win[pre_len : pre_len + limit]
    suf_b = raw_win[pre_len + limit :]
    next_off = offset + len(core_b)
    text = _scrub_windowed_bytes(company.scrubber, pre_b, core_b, suf_b)
    return {
        "session_id": session_id,
        "offset": offset,
        "next_offset": next_off,
        "truncated": next_off < size,
        "content": text,
    }


__all__ = (
    "HEX_40_ANY_RE",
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
    "narrow_agent_status",
    "narrow_connector_kind",
    "narrow_finding_status",
    "narrow_harness",
    "narrow_reconcile_outcome",
    "narrow_resolve_action",
    "narrow_secret_scope",
    "narrow_task_mode",
    "narrow_trigger_kind",
    "opt_bool",
    "opt_dict",
    "opt_int",
    "opt_str",
    "opt_str_list",
    "parse_pagination",
    "read_bounded_body",
    "read_host_token",
    "read_json_obj",
    "read_session_log_bounded",
    "req_str",
    "sanitize_sse_event_name",
    "scrubbed_error_response",
)
