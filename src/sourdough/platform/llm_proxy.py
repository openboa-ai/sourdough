"""Host-side BYOK/ZDR streaming `LlmBudgetProxy` with pinning, live metering, and 0ms pause."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import re
import secrets
import threading
import time
import zlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

import httpx

from sourdough.domain.errors import (
    AuthError,
    BadGatewayError,
    ForbiddenError,
    GatewayTimeoutError,
    PolicyDeniedError,
    SourdoughError,
    ValidationError,
)
from sourdough.platform.db import DatabaseError
from sourdough.platform.llm_codec import (
    DEFAULT_MODEL_RATES,
    MODEL_NAME_RE,
    PROVIDER_DEFAULT_BASE_URLS,
    ModelRate,
    ProviderName,
    ProxyUsage,
    UsageCounts,
    apply_anthropic_1h_fallback,
    build_upstream_headers,
    compute_token_cost_micros,
    extract_json_body_usage,
    extract_sse_delta_bytes,
    extract_usage_from_obj,
    find_sse_separator,
    merge_usage,
    parse_sse_block_json,
    prepare_inference_json_body,
    validate_inference_path,
    validate_upstream_base_url,
)
from sourdough.platform.secrets import PemStreamScrubber, SecretScrubber

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping

    from sourdough.domain.ports import SecretStore

_HEX_64_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}\Z")
_MAX_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024
_EMIT_MIN_MICROS: Final[int] = 10_000
_EMIT_MIN_INTERVAL_S: Final[float] = 0.5


@dataclass(frozen=True, slots=True)
class ProxySessionBinding:
    """Server-owned session token binding for one active worker session."""

    session_id: str
    task_id: str
    agent_id: str
    provider: ProviderName
    pinned_model: str
    secret_store_ref: str
    upstream_base_url: str


@dataclass(frozen=True, slots=True)
class ProxyResult:
    """Bounded scrubbed upstream inference response and exact integer usage."""

    status_code: int
    content_type: str
    body: bytes
    usage: ProxyUsage | None


@dataclass(slots=True)
class ProxyStream:
    """Live scrubbed upstream inference stream handle for ASGI `StreamingResponse`."""

    status_code: int
    content_type: str
    _iter_fn: Callable[[], AsyncGenerator[bytes]]
    _close_fn: Callable[[], Awaitable[None]]
    _is_active_fn: Callable[[], bool]
    final_usage: ProxyUsage | None = None
    _started: bool = False
    _closed: bool = False

    def is_revoked(self) -> bool:
        """Return True once the owning proxy session token has been revoked."""
        return not self._is_active_fn()

    def iter_chunks(self) -> AsyncGenerator[bytes]:
        """Return async chunk iterator yielding live scrubbed bytes."""
        if self._started:
            raise RuntimeError("ProxyStream has already been consumed.")
        self._started = True
        return self._iter_fn()

    async def aclose(self) -> None:
        """Idempotently close the upstream response and release in-flight tracking."""
        if self._closed:
            return
        self._closed = True
        await self._close_fn()


class _StreamMeter:
    """Tracks monotonic cumulative usage and emits coalesced off-loop deltas."""

    def __init__(
        self,
        *,
        rate_cards: Mapping[str, ModelRate],
        on_usage: Callable[[str, ProxyUsage], None] | None,
        is_active: Callable[[], bool],
        is_aborted: Callable[[], bool],
        mark_aborted: Callable[[], None],
        binding: ProxySessionBinding,
        req_1h: bool,
        request_bytes: int = 0,
        billable_status: bool = True,
    ) -> None:
        self._rate_cards, self._on_usage, self._is_active = rate_cards, on_usage, is_active
        self._is_aborted, self._mark_aborted = is_aborted, mark_aborted
        self._binding, self._req_1h = binding, req_1h
        self._billable_status = billable_status
        self._est_in = max(1, (request_bytes + 3) // 4) if billable_status else 0
        self._est_out_bytes = 0
        self._running: UsageCounts | None = None
        self._saw_terminal = False
        self._saw_error = False
        self._reported = UsageCounts(0, 0, 0, 0, 0)
        self._reported_cost = 0
        self._emitted_partial = False
        self._has_emitted = False
        self._finalized_exact = False
        self._last_emit_ts = 0.0
        self._inflight_emit: (
            tuple[asyncio.Task[None], UsageCounts, ProxyUsage, ProxyUsage] | None
        ) = None

    def _effective_partial_counts(self) -> UsageCounts | None:
        if not self._billable_status:
            return self._running
        est_out = (self._est_out_bytes + 3) // 4
        return merge_usage(self._running, UsageCounts(self._est_in, 0, 0, 0, est_out))

    def _compute_delta(
        self, counts: UsageCounts, *, basis: Literal["exact_proxy", "partial_proxy"]
    ) -> tuple[UsageCounts, ProxyUsage, ProxyUsage | None]:
        e, _ = apply_anthropic_1h_fallback(
            self._binding.provider, counts, requested_1h_cache=self._req_1h
        )
        cost = compute_token_cost_micros(
            model=self._binding.pinned_model,
            input_tokens=e.inp,
            cached_input_tokens=e.crd,
            cache_creation_input_tokens=e.cw,
            cache_creation_1h_input_tokens=e.c1h,
            output_tokens=e.out,
            rate_cards=self._rate_cards,
        )
        eff: Literal["exact_proxy", "partial_proxy"] = (
            "partial_proxy" if self._is_aborted() else basis
        )
        r = self._reported
        di, dc, dw = max(0, e.inp - r.inp), max(0, e.crd - r.crd), max(0, e.cw - r.cw)
        do, dm, d1 = (
            max(0, e.out - r.out),
            max(0, cost - self._reported_cost),
            max(0, e.c1h - r.c1h),
        )
        upgrade = eff == "exact_proxy" and self._emitted_partial
        downgrade = eff == "partial_proxy" and self._has_emitted and not self._emitted_partial
        total = ProxyUsage(e.inp, e.crd, e.cw, e.out, cost, eff, e.c1h)
        if not (di or dc or dw or do or dm or d1 or upgrade or downgrade):
            return e, total, None
        return e, total, ProxyUsage(di, dc, dw, do, dm, eff, d1)

    def _commit_delta_sync(self, counts: UsageCounts, total: ProxyUsage, delta: ProxyUsage) -> None:
        self._reported = merge_usage(self._reported, counts) or counts
        self._reported_cost = max(self._reported_cost, total.cost_micros)
        self._emitted_partial = delta.cost_basis == "partial_proxy"
        self._has_emitted = True
        self._last_emit_ts = time.monotonic()

    async def emit(
        self,
        counts: UsageCounts,
        *,
        basis: Literal["exact_proxy", "partial_proxy"],
        force: bool = True,
    ) -> ProxyUsage:
        e, total, delta = self._compute_delta(counts, basis=basis)
        if delta is None:
            return total
        now_m = time.monotonic()
        should_flush = (
            force
            or not self._has_emitted
            or delta.cost_micros >= _EMIT_MIN_MICROS
            or (now_m - self._last_emit_ts) >= _EMIT_MIN_INTERVAL_S
        )
        if should_flush:
            if self._on_usage is not None:
                task = asyncio.create_task(
                    asyncio.to_thread(self._on_usage, self._binding.session_id, delta)
                )
                self._inflight_emit = (task, e, total, delta)
                try:
                    await asyncio.shield(task)
                except BaseException:
                    if task.done():
                        self._inflight_emit = None
                        if not task.cancelled() and task.exception() is None:
                            self._commit_delta_sync(e, total, delta)
                    raise
                self._inflight_emit = None
            self._commit_delta_sync(e, total, delta)
        return total

    def record_sse_block_sync(self, block: str) -> None:
        is_done, evt = parse_sse_block_json(block)
        if is_done:
            self._saw_terminal = True
            return
        if isinstance(evt, dict):
            et = evt.get("type")
            self._saw_error = (
                self._saw_error
                or et in {"error", "response.failed", "response.incomplete"}
                or bool(evt.get("error"))
            )
            self._saw_terminal = (
                self._saw_terminal
                or et in {"message_delta", "message_stop", "response.completed"}
                or (
                    self._binding.provider == "google"
                    and isinstance(evt.get("usageMetadata"), dict)
                )
            )
        if self._billable_status:
            delta_b = extract_sse_delta_bytes(evt)
            self._est_out_bytes += delta_b if delta_b else (len(block) // 16 if evt is None else 0)
        self._running = merge_usage(
            self._running, extract_usage_from_obj(self._binding.provider, evt)
        )

    async def flush_live_partial(self) -> None:
        eff_counts = self._effective_partial_counts()
        if eff_counts is not None:
            await self.emit(eff_counts, basis="partial_proxy", force=False)
            if not self._is_active():
                raise asyncio.CancelledError("Session revoked by live budget callback.")

    async def _finalize_with(self, counts: UsageCounts, *, ok: bool) -> ProxyUsage:
        eff: Literal["exact_proxy", "partial_proxy"] = "exact_proxy" if ok else "partial_proxy"
        if eff == "partial_proxy":
            self._mark_aborted()
        out = await self.emit(counts, basis=eff, force=True)
        if out.cost_basis == "exact_proxy":
            self._finalized_exact = True
        return out

    async def finalize_sse(self) -> ProxyUsage | None:
        if self._running is None:
            est = self._effective_partial_counts()
            return None if est is None else await self._finalize_with(est, ok=False)
        counts, dg = apply_anthropic_1h_fallback(
            self._binding.provider, self._running, requested_1h_cache=self._req_1h
        )
        ok = self._saw_terminal and not self._saw_error and not (counts.unk or dg)
        return await self._finalize_with(counts, ok=ok)

    async def finalize_json(self, raw_body: bytes) -> ProxyUsage | None:
        counts, ok = extract_json_body_usage(
            self._binding.provider, raw_body, requested_1h_cache=self._req_1h
        )
        if counts is None:
            est = self._effective_partial_counts()
            return None if est is None else await self._finalize_with(est, ok=False)
        return await self._finalize_with(counts, ok=ok)

    async def _drain_inflight_emit(self) -> bool:
        pending = self._inflight_emit
        if pending is None:
            return False
        task, e, total, delta = pending
        self._inflight_emit = None
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except SourdoughError, DatabaseError, ValueError, RuntimeError, OSError:
                return cancelled
        if task.cancelled() or task.exception() is not None:
            return cancelled
        self._commit_delta_sync(e, total, delta)
        return cancelled

    def _absorb_buffered_sse_sync(self, sse_buf: bytearray) -> None:
        if not sse_buf:
            return
        while (found := find_sse_separator(sse_buf)) is not None:
            sep, adv = found
            block = bytes(sse_buf[:sep]).decode("utf-8", errors="ignore").replace("\r\n", "\n")
            del sse_buf[: sep + adv]
            self.record_sse_block_sync(block)
        if sse_buf:
            tail = bytes(sse_buf).decode("utf-8", errors="ignore").replace("\r\n", "\n")
            sse_buf.clear()
            self.record_sse_block_sync(tail)

    async def _emit_abort_offloop(self, final_counts: UsageCounts) -> bool:
        e, total, delta = self._compute_delta(final_counts, basis="partial_proxy")
        if delta is None:
            return False
        cancelled = False
        if self._on_usage is not None:
            emit_task = asyncio.create_task(
                asyncio.to_thread(self._on_usage, self._binding.session_id, delta)
            )
            while not emit_task.done():
                try:
                    await asyncio.shield(emit_task)
                except asyncio.CancelledError:
                    cancelled = True
            if emit_task.cancelled() or emit_task.exception() is not None:
                return cancelled
        self._commit_delta_sync(e, total, delta)
        return cancelled

    async def finalize_partial_on_abort(self, raw_chunks: list[bytes], sse_buf: bytearray) -> None:
        if self._finalized_exact:
            return
        cancelled = await self._drain_inflight_emit()
        self._mark_aborted()
        with contextlib.suppress(SourdoughError, DatabaseError, ValueError, RuntimeError, OSError):
            self._absorb_buffered_sse_sync(sse_buf)
            counts = self._running
            if counts is None and raw_chunks:
                counts, _ = extract_json_body_usage(
                    self._binding.provider, b"".join(raw_chunks), requested_1h_cache=self._req_1h
                )
            if counts is not None:
                self._running = merge_usage(self._running, counts)
            final_counts = self._effective_partial_counts()
            if final_counts is not None:
                cancelled = (await self._emit_abort_offloop(final_counts)) or cancelled
        if cancelled:
            raise asyncio.CancelledError


class LlmBudgetProxy:
    """Host-side BYOK streaming inference proxy with model pinning, exact micros, and 0ms pause."""

    def __init__(
        self,
        *,
        secret_store: SecretStore,
        scrubber: SecretScrubber | None = None,
        rate_cards: Mapping[str, ModelRate] | None = None,
        on_usage: Callable[[str, ProxyUsage], None] | None = None,
        http_timeout_seconds: float = 180.0,
    ) -> None:
        """Bind server-only `SecretStore`, `SecretScrubber`, rate cards, and usage callback."""
        self._secret_store = secret_store
        self._scrubber = scrubber if scrubber is not None else SecretScrubber()
        self._rate_cards = dict(rate_cards) if rate_cards is not None else dict(DEFAULT_MODEL_RATES)
        self._on_usage = on_usage
        self._timeout = http_timeout_seconds
        self._lock = threading.RLock()
        self._by_token_hash: dict[str, ProxySessionBinding] = {}
        self._by_session: dict[str, tuple[str, ProxySessionBinding]] = {}
        self._inflight: dict[str, set[asyncio.Task[object]]] = {}
        self._aborted_sessions: set[str] = set()
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._stale_close_tasks: set[asyncio.Task[None]] = set()

    def _schedule_close_on_loop(
        self, client: httpx.AsyncClient, loop: asyncio.AbstractEventLoop
    ) -> None:
        def _spawn() -> None:
            task = loop.create_task(client.aclose())
            with self._lock:
                self._stale_close_tasks.add(task)

            def _done(done_task: asyncio.Task[None]) -> None:
                with self._lock:
                    self._stale_close_tasks.discard(done_task)
                with contextlib.suppress(asyncio.CancelledError, RuntimeError, OSError):
                    done_task.exception()

            task.add_done_callback(_done)

        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_spawn)

    def _get_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        old_client: httpx.AsyncClient | None = None
        old_loop: asyncio.AbstractEventLoop | None = None
        with self._lock:
            if self._client is None or self._client.is_closed or self._client_loop is not loop:
                if self._client is not None and not self._client.is_closed:
                    old_client, old_loop = self._client, self._client_loop
                self._client = httpx.AsyncClient(
                    follow_redirects=False,
                    trust_env=False,
                    timeout=httpx.Timeout(self._timeout, connect=15.0),
                )
                self._client_loop = loop
            client = self._client
        if old_client is not None and old_loop is not None and old_loop.is_running():
            self._schedule_close_on_loop(old_client, old_loop)
        return client

    async def aclose(self) -> None:
        """Close the pooled upstream `httpx.AsyncClient` idempotently."""
        loop = asyncio.get_running_loop()
        with self._lock:
            client, self._client = self._client, None
            client_loop, self._client_loop = self._client_loop, None
        if client is not None and not client.is_closed:
            if client_loop is None or client_loop is loop:
                await client.aclose()
            elif client_loop.is_running():
                self._schedule_close_on_loop(client, client_loop)

    def issue_token(
        self,
        *,
        session_id: str,
        task_id: str,
        agent_id: str,
        provider: ProviderName,
        pinned_model: str,
        secret_store_ref: str,
        upstream_base_url: str | None = None,
    ) -> str:
        """Issue one ephemeral CSPRNG proxy token pinned to a priced `(provider, model)` pair."""
        if not MODEL_NAME_RE.fullmatch(pinned_model):
            raise ValidationError("invalid_model", f"Invalid model identifier: {pinned_model!r}")
        if pinned_model not in self._rate_cards:
            raise PolicyDeniedError("unpriced_model", f"Model {pinned_model!r} is unpriced.")
        if provider not in PROVIDER_DEFAULT_BASE_URLS:
            raise ValidationError("invalid_provider", f"Unsupported provider: {provider!r}")
        base_url = validate_upstream_base_url(
            upstream_base_url or PROVIDER_DEFAULT_BASE_URLS[provider]
        )
        token = secrets.token_hex(32)
        tok_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        binding = ProxySessionBinding(
            session_id, task_id, agent_id, provider, pinned_model, secret_store_ref, base_url
        )
        with self._lock:
            self._revoke_session_locked(session_id)
            self._by_token_hash[tok_hash] = binding
            self._by_session[session_id] = (tok_hash, binding)
        return token

    def _cancel_tasks_threadsafe(self, tasks: set[asyncio.Task[object]]) -> None:
        for task in tasks:
            if not task.done():
                with contextlib.suppress(RuntimeError):
                    task.get_loop().call_soon_threadsafe(task.cancel)

    def _revoke_session_locked(self, session_id: str) -> None:
        existing = self._by_session.pop(session_id, None)
        if existing is not None:
            self._by_token_hash.pop(existing[0], None)
        self._aborted_sessions.discard(session_id)
        self._cancel_tasks_threadsafe(self._inflight.pop(session_id, set()))

    def _is_session_aborted(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._aborted_sessions

    def _mark_session_aborted(self, session_id: str) -> None:
        with self._lock:
            if session_id in self._by_session:
                self._aborted_sessions.add(session_id)

    def revoke_session(self, session_id: str) -> None:
        """Revoke one session proxy token and cancel any in-flight upstream streams in 0ms."""
        with self._lock:
            self._revoke_session_locked(session_id)

    def revoke_all(self) -> int:
        """Revoke ALL active proxy tokens and cancel every in-flight stream (`0ms` Pause)."""
        with self._lock:
            count = len(self._by_session)
            self._by_token_hash.clear()
            self._by_session.clear()
            self._aborted_sessions.clear()
            tasks = {t for grp in self._inflight.values() for t in grp}
            self._inflight.clear()
        self._cancel_tasks_threadsafe(tasks)
        return count

    def _authenticate(self, bearer_token: str) -> tuple[str, ProxySessionBinding]:
        if not isinstance(bearer_token, str) or not _HEX_64_RE.fullmatch(bearer_token):
            raise AuthError("invalid_proxy_token", "Invalid or revoked LLM proxy token.")
        tok_hash = hashlib.sha256(bearer_token.encode("ascii")).hexdigest()
        with self._lock:
            for stored_hash, binding in self._by_token_hash.items():
                if hmac.compare_digest(stored_hash, tok_hash):
                    return stored_hash, binding
        raise AuthError("invalid_proxy_token", "Invalid or revoked LLM proxy token.")

    def verify_provider_token(self, *, bearer_token: str, provider: ProviderName) -> None:
        """Fail closed before reading HTTP bodies if bearer token is invalid or wrong provider."""
        _, binding = self._authenticate(bearer_token)
        if binding.provider != provider:
            raise ForbiddenError("provider_pin_violation", "Token bound to a different provider.")

    def _is_token_active(self, session_id: str, tok_hash: str) -> bool:
        with self._lock:
            cur = self._by_session.get(session_id)
            return cur is not None and cur[0] == tok_hash

    def _scrub_with(self, raw: bytes, api_scrubber: SecretScrubber) -> bytes:
        return self._scrubber.scrub_bytes(api_scrubber.scrub_bytes(raw))

    def _bad_gateway_error(
        self, exc: BaseException, api_scrubber: SecretScrubber
    ) -> BadGatewayError:
        safe = api_scrubber.scrub_text(self._scrubber.scrub_text(str(exc)))
        return BadGatewayError("llm_upstream_error", f"LLM upstream failed: {safe}")

    def _discard_inflight_locked(self, session_id: str, task: asyncio.Task[object] | None) -> None:
        if task is not None and (grp := self._inflight.get(session_id)) is not None:
            grp.discard(task)
            if not grp:
                self._inflight.pop(session_id, None)

    def _handoff_inflight_or_fail(
        self,
        tok_hash: str,
        binding: ProxySessionBinding,
        old_task: asyncio.Task[object] | None,
        new_task: asyncio.Task[object] | None,
    ) -> None:
        with self._lock:
            if old_task is not new_task:
                self._discard_inflight_locked(binding.session_id, old_task)
            cur = self._by_session.get(binding.session_id)
            if cur is None or cur[0] != tok_hash or cur[1] is not binding:
                raise AuthError("proxy_token_revoked", "LLM proxy token was revoked.")
            if new_task is not None:
                self._inflight.setdefault(binding.session_id, set()).add(new_task)

    def _unregister_inflight(self, session_id: str, task: asyncio.Task[object] | None) -> None:
        with self._lock:
            self._discard_inflight_locked(session_id, task)

    def _make_decompressor(self, resp: httpx.Response) -> zlib._Decompress | None:
        enc = resp.headers.get("content-encoding", "").strip().lower()
        if enc in {"", "identity"}:
            return None
        if enc in {"gzip", "deflate"}:
            return zlib.decompressobj(16 + zlib.MAX_WBITS if enc == "gzip" else zlib.MAX_WBITS)
        raise BadGatewayError("upstream_unsupported_encoding", f"Unsupported encoding: {enc!r}")

    def _decompress_part(
        self, decomp: zlib._Decompress, chunk: bytes | None, remaining: int
    ) -> bytes:
        try:
            part = (
                decomp.flush(remaining + 1)
                if chunk is None
                else decomp.decompress(chunk, remaining + 1)
            )
        except zlib.error as exc:
            raise BadGatewayError("corrupt_upstream_gzip", "Invalid compressed body.") from exc
        if len(part) > remaining or (chunk is not None and decomp.unconsumed_tail):
            raise BadGatewayError("proxy_response_too_large", "Decompressed body exceeded 16 MiB.")
        return part

    async def _iter_decompressed_bounded(
        self, resp: httpx.Response, decomp: zlib._Decompress | None
    ) -> AsyncIterator[bytes]:
        total = 0
        async for chunk in resp.aiter_raw():
            if not chunk:
                continue
            rem = _MAX_RESPONSE_BYTES - total
            if decomp is None:
                if len(chunk) > rem:
                    raise BadGatewayError("proxy_response_too_large", "Response exceeded 16 MiB.")
                total += len(chunk)
                yield chunk
                continue
            part = self._decompress_part(decomp, chunk, rem)
            total += len(part)
            if part:
                yield part
        if decomp is not None:
            flushed = self._decompress_part(decomp, None, _MAX_RESPONSE_BYTES - total)
            if flushed:
                yield flushed

    async def _stream_sse_response(
        self,
        resp: httpx.Response,
        decomp: zlib._Decompress | None,
        meter: _StreamMeter,
        api_scrubber: SecretScrubber,
        sse_buf: bytearray,
        stream_ref: ProxyStream,
    ) -> AsyncIterator[bytes]:
        frame_scrubber = PemStreamScrubber(api_scrubber, self._scrubber)
        async for data in self._iter_decompressed_bounded(resp, decomp):
            scan_start = max(0, len(sse_buf) - 3)
            sse_buf.extend(data)
            ready: list[tuple[str, bytes]] = []
            while (found := find_sse_separator(sse_buf, scan_start)) is not None:
                sep, adv = found
                frame_bytes = bytes(sse_buf[: sep + adv])
                blk = bytes(sse_buf[:sep]).decode("utf-8", errors="ignore").replace("\r\n", "\n")
                del sse_buf[: sep + adv]
                scan_start = 0
                ready.append((blk, frame_bytes))
            for blk, _ in ready:
                meter.record_sse_block_sync(blk)
            if ready:
                await meter.flush_live_partial()
            for _, frame_bytes in ready:
                yield frame_scrubber.scrub_sse_frame(frame_bytes)
        if sse_buf:
            tail = bytes(sse_buf)
            sse_buf.clear()
            meter.record_sse_block_sync(tail.decode("utf-8", errors="ignore").replace("\r\n", "\n"))
            await meter.flush_live_partial()
            yield frame_scrubber.scrub_sse_frame(tail)
        stream_ref.final_usage = await meter.finalize_sse()

    async def _read_json_result(
        self,
        resp: httpx.Response,
        decomp: zlib._Decompress | None,
        ct: str,
        deadline: float,
        session_id: str,
        open_task: asyncio.Task[object] | None,
        meter: _StreamMeter,
        api_scrubber: SecretScrubber,
    ) -> ProxyResult:
        raw_chunks: list[bytes] = []
        metered = False
        try:
            async with asyncio.timeout(max(0.001, deadline - time.monotonic())):
                async for data in self._iter_decompressed_bounded(resp, decomp):
                    raw_chunks += (data,)
                body = b"".join(raw_chunks)
                usage = await meter.finalize_json(body)
                metered = True
                return ProxyResult(
                    resp.status_code,
                    ct,
                    self._scrub_with(body, api_scrubber) if body else b"",
                    usage,
                )
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise GatewayTimeoutError("llm_upstream_timeout", "LLM upstream timed out.") from exc
        except (httpx.HTTPError, httpx.StreamError) as exc:
            raise self._bad_gateway_error(exc, api_scrubber) from None
        finally:
            try:
                if not metered:
                    await meter.finalize_partial_on_abort(raw_chunks, bytearray())
            finally:
                try:
                    await resp.aclose()
                finally:
                    self._unregister_inflight(session_id, open_task)

    def _require_token_active(self, session_id: str, tok_hash: str) -> None:
        if not self._is_token_active(session_id, tok_hash):
            raise AuthError("proxy_token_revoked", "LLM proxy token was revoked.")

    async def _send_upstream_stream(
        self,
        tok_hash: str,
        binding: ProxySessionBinding,
        url: str,
        rewritten: bytes,
        headers: dict[str, str],
        api_scrubber: SecretScrubber,
        open_task: asyncio.Task[object] | None,
    ) -> tuple[httpx.Response, zlib._Decompress | None]:
        self._handoff_inflight_or_fail(tok_hash, binding, None, open_task)
        client = self._get_client()
        req = client.build_request("POST", url, content=rewritten, headers=headers)
        try:
            async with asyncio.timeout(self._timeout):
                resp = await client.send(req, stream=True)
        except (httpx.TimeoutException, TimeoutError) as exc:
            self._unregister_inflight(binding.session_id, open_task)
            raise GatewayTimeoutError("llm_upstream_timeout", "LLM upstream timed out.") from exc
        except (httpx.HTTPError, httpx.StreamError) as exc:
            self._unregister_inflight(binding.session_id, open_task)
            raise self._bad_gateway_error(exc, api_scrubber) from None
        except BaseException:
            self._unregister_inflight(binding.session_id, open_task)
            raise
        try:
            self._require_token_active(binding.session_id, tok_hash)
            return resp, self._make_decompressor(resp)
        except BaseException:
            try:
                await resp.aclose()
            finally:
                self._unregister_inflight(binding.session_id, open_task)
            raise

    async def open_inference_stream(
        self,
        *,
        bearer_token: str,
        provider: ProviderName,
        raw_path: str,
        raw_body: bytes,
        caller_headers: Mapping[str, str],
    ) -> ProxyResult | ProxyStream:
        """Validate request; buffer non-SSE JSON before headers or return live SSE `ProxyStream`."""
        tok_hash, binding = self._authenticate(bearer_token)
        if binding.provider != provider:
            raise ForbiddenError("provider_pin_violation", "Token bound to a different provider.")
        clean_path, clean_query = validate_inference_path(provider, raw_path, binding.pinned_model)
        rewritten, req_1h = prepare_inference_json_body(
            provider=binding.provider,
            pinned_model=binding.pinned_model,
            clean_path=clean_path,
            raw_body=raw_body,
        )
        api_key = self._secret_store.get(binding.secret_store_ref)
        api_scrubber = SecretScrubber((api_key,))
        headers = build_upstream_headers(
            provider=binding.provider, api_key=api_key, caller_headers=caller_headers
        )
        url = f"{binding.upstream_base_url}{clean_path}" + (
            f"?{clean_query}" if clean_query else ""
        )
        deadline, open_task = time.monotonic() + self._timeout, asyncio.current_task()
        resp, decomp = await self._send_upstream_stream(
            tok_hash, binding, url, rewritten, headers, api_scrubber, open_task
        )
        ct = resp.headers.get("content-type", "application/json")
        meter = _StreamMeter(
            rate_cards=self._rate_cards,
            on_usage=self._on_usage,
            is_active=lambda: self._is_token_active(binding.session_id, tok_hash),
            is_aborted=lambda: self._is_session_aborted(binding.session_id),
            mark_aborted=lambda: self._mark_session_aborted(binding.session_id),
            binding=binding,
            req_1h=req_1h,
            request_bytes=len(rewritten),
            billable_status=(200 <= resp.status_code < 300),
        )
        if not ct.lower().startswith("text/event-stream"):
            return await self._read_json_result(
                resp, decomp, ct, deadline, binding.session_id, open_task, meter, api_scrubber
            )
        sse_buf = bytearray()
        stream_ref: ProxyStream

        async def _close_stream() -> None:
            try:
                await resp.aclose()
            finally:
                self._unregister_inflight(binding.session_id, open_task)

        async def _iter_chunks() -> AsyncGenerator[bytes]:
            stream_task, metered = asyncio.current_task(), False
            try:
                self._handoff_inflight_or_fail(tok_hash, binding, open_task, stream_task)
                async with asyncio.timeout(max(0.001, deadline - time.monotonic())):
                    async for out_chunk in self._stream_sse_response(
                        resp, decomp, meter, api_scrubber, sse_buf, stream_ref
                    ):
                        yield out_chunk
                    metered = True
            except AuthError as exc:
                raise asyncio.CancelledError("Proxy token revoked before stream read.") from exc
            except (httpx.TimeoutException, TimeoutError) as exc:
                raise GatewayTimeoutError(
                    "llm_upstream_timeout", "LLM upstream timed out."
                ) from exc
            except (httpx.HTTPError, httpx.StreamError) as exc:
                raise self._bad_gateway_error(exc, api_scrubber) from None
            finally:
                try:
                    if not metered:
                        await meter.finalize_partial_on_abort([], sse_buf)
                finally:
                    try:
                        await stream_ref.aclose()
                    finally:
                        self._unregister_inflight(binding.session_id, stream_task)

        stream_ref = ProxyStream(
            resp.status_code,
            ct,
            _iter_chunks,
            _close_stream,
            lambda: self._is_token_active(binding.session_id, tok_hash),
        )
        return stream_ref
