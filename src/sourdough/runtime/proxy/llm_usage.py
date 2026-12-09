"""Per-shift LLM usage accumulator, peak context tracker & turn ceiling."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
import structlog
from starlette.responses import JSONResponse

from sourdough.foundation.contracts.proxy import (
    BudgetCheckDecision,
    UsageRecordInput,
    UsageSink,
)
from sourdough.foundation.contracts.state_models import BillingMode
from sourdough.foundation.errors import SourdoughError
from sourdough.runtime.proxy.body import MAX_LLM_BODY_BYTES
from sourdough.runtime.proxy.llm_codec import ProviderEndpoint, extract_tokens_from_body

_MAX_USAGE_HEAD_BYTES = 64 * 1024
_MAX_USAGE_TAIL_BYTES = 512 * 1024
_UTC_DAY_NS = 86_400 * 1_000_000_000


class BoundedUsageCapture:
    """Bounded head+tail byte collector so multi-MiB SSE streams cannot OOM Plane 1."""

    __slots__ = ("_head", "_tail", "_truncated")

    def __init__(self) -> None:
        self._head = bytearray()
        self._tail = bytearray()
        self._truncated = False

    def feed(self, chunk: bytes) -> None:
        if len(self._head) < _MAX_USAGE_HEAD_BYTES:
            take = min(len(chunk), _MAX_USAGE_HEAD_BYTES - len(self._head))
            self._head.extend(chunk[:take])
            chunk = chunk[take:]
        if not chunk:
            return
        self._tail.extend(chunk)
        if len(self._tail) > _MAX_USAGE_TAIL_BYTES:
            del self._tail[: len(self._tail) - _MAX_USAGE_TAIL_BYTES]
            self._truncated = True

    def snapshot(self) -> bytes:
        if not self._tail:
            return bytes(self._head)
        sep = b"\n" if self._truncated else b""
        return bytes(self._head) + sep + bytes(self._tail)


@dataclass
class _UsageTotals:
    agent_id: str
    shift_id: str
    provider: str
    model: str
    billing_mode: BillingMode
    request_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    peak_context_tokens: int = 0
    reasoning_tokens: int = 0
    router_reason: str | None = None
    recorded_at_ns: int = 0

    def to_input(self) -> UsageRecordInput:
        return UsageRecordInput(
            agent_id=self.agent_id,
            shift_id=self.shift_id,
            provider=self.provider,
            model=self.model,
            billing_mode=self.billing_mode,
            request_count=self.request_count,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cached_tokens=self.cached_tokens,
            peak_context_tokens=self.peak_context_tokens,
            reasoning_tokens=self.reasoning_tokens,
            router_reason=self.router_reason,
            recorded_at_ns=self.recorded_at_ns,
        )


async def bounded_http_send(
    client: httpx.AsyncClient | None,
    *,
    method: str,
    url: str,
    headers: dict[str, str],
    content: bytes,
) -> httpx.Response:
    """Execute one upstream HTTP request with bounded response buffering."""

    async def _fetch(cli: httpx.AsyncClient) -> httpx.Response:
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

    if client is not None:
        return await _fetch(client)
    async with httpx.AsyncClient(timeout=180.0) as tmp:
        return await _fetch(tmp)


def llm_transport_error_response(*, status_code: int, code: str, message: str) -> JSONResponse:
    """Return structured retryable 502/504 response when upstream LLM transport fails."""
    return JSONResponse(
        {
            "ok": False,
            "error": {"code": code, "message": message, "retryable": True},
        },
        status_code=status_code,
    )


def budget_exceeded_response(decision: BudgetCheckDecision) -> JSONResponse:
    """Return provider-compatible HTTP 429 budget_exceeded response."""
    return JSONResponse(
        {
            "ok": False,
            "error": {
                "type": "rate_limit_error",
                "code": "budget_exceeded",
                "scope": decision.scope,
                "resets_at_ns": decision.resets_at_ns,
                "message": decision.reason,
                "retryable": False,
            },
        },
        status_code=429,
    )


def shift_turn_limit_response(*, shift_id: str, limit: int) -> JSONResponse:
    """Return provider-compatible HTTP 429 shift_turn_limit response."""
    return JSONResponse(
        {
            "ok": False,
            "error": {
                "type": "rate_limit_error",
                "code": "shift_turn_limit",
                "message": (
                    f"Shift '{shift_id}' reached operational ceiling "
                    f"max_llm_requests_per_shift={limit} (shift_turn_limit)."
                ),
                "hint": (
                    "Save state to your personal directory and exit cleanly; remaining work "
                    "will resume in a fresh shift with your ShiftReceipt summary."
                ),
                "retryable": False,
            },
        },
        status_code=429,
    )


class ShiftUsageTracker:
    """Thread-safe per-shift LLM request counter, peak context & token accumulator."""

    def __init__(
        self,
        usage_sink: UsageSink | None = None,
        on_turn_usage: Callable[[str, str, str, int, int], object] | None = None,
    ) -> None:
        self._usage_sink = usage_sink
        self._on_turn_usage = on_turn_usage
        self._lock = threading.Lock()
        self._totals: dict[tuple[str, str, str, BillingMode], _UsageTotals] = {}
        self._daily_totals: dict[tuple[str, str, str, BillingMode, int], _UsageTotals] = {}
        self._request_counts: dict[str, int] = {}

    def acquire_turn(self, shift_id: str, *, max_requests: int) -> bool:
        """Increment per-shift request count; return False when operational ceiling is exceeded."""
        with self._lock:
            current = self._request_counts.get(shift_id, 0)
            if max_requests > 0 and current >= max_requests:
                return False
            self._request_counts[shift_id] = current + 1
            return True

    def record_turn(
        self,
        *,
        agent_id: str,
        shift_id: str,
        endpoint: ProviderEndpoint,
        body: bytes,
        router_reason: str | None = None,
    ) -> None:
        """Parse provider response tokens and update shift totals + peak single-request context."""
        extracted = extract_tokens_from_body(body)
        if extracted is None:
            return
        model, in_tok, out_tok, cached, reasoning = extracted
        day_start_ns = (time.time_ns() // _UTC_DAY_NS) * _UTC_DAY_NS
        key = (shift_id, endpoint.provider, model, endpoint.billing_mode)
        dkey = (*key, day_start_ns)
        with self._lock:
            totals = self._totals.get(key)
            if totals is None:
                totals = _UsageTotals(
                    agent_id=agent_id,
                    shift_id=shift_id,
                    provider=endpoint.provider,
                    model=model,
                    billing_mode=endpoint.billing_mode,
                    router_reason=router_reason,
                )
                self._totals[key] = totals
            dtot = self._daily_totals.get(dkey)
            if dtot is None:
                dtot = _UsageTotals(
                    agent_id=agent_id,
                    shift_id=shift_id,
                    provider=endpoint.provider,
                    model=model,
                    billing_mode=endpoint.billing_mode,
                    router_reason=router_reason,
                    recorded_at_ns=day_start_ns,
                )
                self._daily_totals[dkey] = dtot
            for bucket in (totals, dtot):
                bucket.request_count += 1
                bucket.input_tokens += in_tok
                bucket.output_tokens += out_tok
                bucket.cached_tokens += cached
                bucket.peak_context_tokens = max(bucket.peak_context_tokens, in_tok)
                bucket.reasoning_tokens += reasoning
            turn_num = totals.request_count
        if self._on_turn_usage is not None:
            try:
                self._on_turn_usage(agent_id, shift_id, model, turn_num, in_tok + out_tok)
            except (
                SourdoughError,
                OSError,
                TimeoutError,
                RuntimeError,
                ValueError,
                KeyError,
            ) as exc:
                structlog.get_logger().warning(
                    "shift_usage_observer_failed",
                    shift_id=shift_id,
                    model=model,
                    error=str(exc),
                )

    def snapshot_shift(self, shift_id: str) -> tuple[UsageRecordInput, ...]:
        """Return non-destructive usage snapshot for ShiftReceipt assembly prior to flush."""
        with self._lock:
            return tuple(t.to_input() for k, t in self._totals.items() if k[0] == shift_id)

    def snapshot_all(self) -> tuple[UsageRecordInput, ...]:
        """Return non-destructive UTC-day-bucketed snapshot of all active in-flight shift usage."""
        with self._lock:
            return tuple(t.to_input() for t in self._daily_totals.values())

    def flush_shift(
        self, shift_id: str, *, usage_sink: UsageSink | None = None
    ) -> list[UsageRecordInput]:
        """Flush accumulated token totals for one settled shift into UsageSink."""
        with self._lock:
            self._request_counts.pop(shift_id, None)
            keys = [k for k in self._totals if k[0] == shift_id]
            flushed = [self._totals.pop(k).to_input() for k in keys]
            for dk in [k for k in self._daily_totals if k[0] == shift_id]:
                self._daily_totals.pop(dk, None)
        sink = usage_sink if usage_sink is not None else self._usage_sink
        if sink is not None:
            for rec in flushed:
                sink.record_shift_usage(rec)
        return flushed
