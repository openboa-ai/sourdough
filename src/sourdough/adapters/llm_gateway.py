"""Provider-native `LlmGateway` adapter (`anthropic`, `openai`, `google`, `openai-compat`)."""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import TYPE_CHECKING

import httpx

from sourdough.adapters.llm_streaming import (
    PartialStreamUsage,
    StreamCancelledError,
    consume_provider_sse_stream,
)
from sourdough.foundation.errors import (
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ports import (
    LlmMessage,
    LlmRequest,
    LlmResponse,
    LlmToolCall,
    StreamDeltaCallback,
)
from sourdough.foundation.types import canonical_json_dumps, is_cli_adapter_kind

if TYPE_CHECKING:
    from collections.abc import Coroutine, Sequence

    from sourdough.foundation.types import CancellationToken, JsonValue


DEFAULT_NATIVE_SEARCH_INPUT_TOKENS_PER_CALL = 32_768


@dataclass(frozen=True, slots=True)
class ModelRateCard:
    """Exact USD micro-units per 1M tokens (uncached/cached/cache-write/output) and per search."""

    input_micros_per_1m: int
    output_micros_per_1m: int
    native_search_micros: int = 10_000
    cached_input_micros_per_1m: int | None = None
    cache_creation_input_micros_per_1m: int | None = None
    native_search_input_tokens_per_call: int = DEFAULT_NATIVE_SEARCH_INPUT_TOKENS_PER_CALL
    max_output_tokens_ceiling: int = 128_000


DEFAULT_RATE_CARDS: dict[str, ModelRateCard] = {
    "gpt-6-luna": ModelRateCard(
        input_micros_per_1m=250_000,
        output_micros_per_1m=2_000_000,
        cached_input_micros_per_1m=125_000,
    ),
    "gpt-6.2-sol": ModelRateCard(
        input_micros_per_1m=2_500_000,
        output_micros_per_1m=15_000_000,
        cached_input_micros_per_1m=1_250_000,
    ),
    "gpt-5.6-luna": ModelRateCard(250_000, 2_000_000, cached_input_micros_per_1m=125_000),
    "gpt-5.6-terra": ModelRateCard(1_250_000, 10_000_000, cached_input_micros_per_1m=625_000),
    "gpt-5.6-sol": ModelRateCard(2_500_000, 15_000_000, cached_input_micros_per_1m=1_250_000),
    "gpt-5.4": ModelRateCard(2_500_000, 15_000_000, cached_input_micros_per_1m=250_000),
    "gpt-5.3-codex": ModelRateCard(1_750_000, 14_000_000, cached_input_micros_per_1m=175_000),
    "gpt-5.2-codex": ModelRateCard(1_750_000, 14_000_000, cached_input_micros_per_1m=175_000),
    "o3": ModelRateCard(2_000_000, 8_000_000, cached_input_micros_per_1m=500_000),
    "gpt-4o-mini": ModelRateCard(
        input_micros_per_1m=150_000,
        output_micros_per_1m=600_000,
        native_search_micros=25_000,
        cached_input_micros_per_1m=75_000,
        max_output_tokens_ceiling=16_384,
    ),
    "claude-sonnet-4": ModelRateCard(
        input_micros_per_1m=3_000_000,
        output_micros_per_1m=15_000_000,
        cached_input_micros_per_1m=300_000,
        cache_creation_input_micros_per_1m=3_750_000,
        max_output_tokens_ceiling=64_000,
    ),
    "claude-sonnet-4-5": ModelRateCard(
        3_000_000,
        15_000_000,
        cached_input_micros_per_1m=300_000,
        cache_creation_input_micros_per_1m=3_750_000,
        max_output_tokens_ceiling=64_000,
    ),
    "claude-opus-4-6": ModelRateCard(
        5_000_000,
        25_000_000,
        cached_input_micros_per_1m=500_000,
        cache_creation_input_micros_per_1m=6_250_000,
    ),
    "gemini-2.5-flash": ModelRateCard(
        input_micros_per_1m=300_000,
        output_micros_per_1m=2_500_000,
        cached_input_micros_per_1m=30_000,
        max_output_tokens_ceiling=65_536,
    ),
    "gemini-2.5-pro": ModelRateCard(
        1_250_000, 10_000_000, cached_input_micros_per_1m=125_000, max_output_tokens_ceiling=65_536
    ),
    "test-model": ModelRateCard(
        input_micros_per_1m=100_000,
        output_micros_per_1m=200_000,
        cached_input_micros_per_1m=50_000,
    ),
}


def calculate_exact_cost_micros(
    *,
    rate: ModelRateCard,
    input_tokens: int,
    output_tokens: int,
    native_search_calls: int = 0,
    cached_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
) -> int:
    """Compute exact integer USD micro-units using `Decimal` `ROUND_CEILING` (`>= 1` if > 0)."""
    total_in = max(0, input_tokens)
    cache_create_in = max(0, min(cache_creation_input_tokens, total_in))
    cached_in = max(0, min(cached_input_tokens, total_in - cache_create_in))
    uncached_in = total_in - cache_create_in - cached_in
    cached_rate = (
        rate.cached_input_micros_per_1m
        if rate.cached_input_micros_per_1m is not None
        else rate.input_micros_per_1m
    )
    cache_create_rate = (
        rate.cache_creation_input_micros_per_1m
        if rate.cache_creation_input_micros_per_1m is not None
        else (rate.input_micros_per_1m * 5 + 3) // 4
    )
    in_cost = (
        Decimal(uncached_in) * Decimal(rate.input_micros_per_1m)
        + Decimal(cached_in) * Decimal(cached_rate)
        + Decimal(cache_create_in) * Decimal(cache_create_rate)
    ) / Decimal(1_000_000)
    out_cost = (Decimal(max(0, output_tokens)) * Decimal(rate.output_micros_per_1m)) / Decimal(
        1_000_000,
    )
    search_cost = Decimal(max(0, native_search_calls)) * Decimal(rate.native_search_micros)
    total = in_cost + out_cost + search_cost
    if total <= 0:
        return 0
    return max(1, int(total.to_integral_value(rounding=ROUND_CEILING)))


def supports_bounded_native_web_search(adapter_kind: str) -> bool:
    """Return True strictly for providers that enforce a server-side search-call cap."""
    return adapter_kind in {"openai-native", "anthropic-native"}


class ProviderNativeLlmGateway:
    """HTTP-native async `LlmGateway` supporting all four canonical provider protocols."""

    def __init__(
        self,
        *,
        rate_cards: Mapping[str, ModelRateCard] | None = None,
        timeout_seconds: float = 120.0,
        max_response_bytes: int = 10 * 1024 * 1024,
    ) -> None:
        """Initialize provider-native LLM gateway with explicit rate cards and response cap."""
        self._rates: dict[str, ModelRateCard] = dict(DEFAULT_RATE_CARDS)
        if rate_cards is not None:
            self._rates.update(rate_cards)
        self._timeout = timeout_seconds
        self._max_response_bytes = max(1024, max_response_bytes)

    def _rate_for(self, model: str) -> ModelRateCard:
        rate = self._rates.get(model)
        if rate is None:
            raise ValidationError(
                "unknown_model_rate_card",
                f"No rate card configured for model '{model}'; refusing to record $0 cost.",
            )
        return rate

    def estimate_max_cost_micros(self, request: LlmRequest) -> int:
        """Compute conservative worst-case `call_max_micros` using UTF-8 byte upper bound."""
        rate = self._rate_for(request.model)
        msg_bytes = sum(
            32
            + len(m.content.encode("utf-8"))
            + len((m.tool_call_id or "").encode("utf-8"))
            + len((m.provider_opaque_json or "").encode("utf-8"))
            + sum(
                24
                + len(tc.tool_call_id.encode("utf-8"))
                + len(tc.name.encode("utf-8"))
                + len(canonical_json_dumps(tc.arguments).encode("utf-8"))
                for tc in m.tool_calls
            )
            for m in request.messages
        )
        tool_bytes = sum(
            64
            + len(t.name.encode("utf-8"))
            + len(t.description.encode("utf-8"))
            + len(canonical_json_dumps(t.input_schema).encode("utf-8"))
            for t in request.tools
        )
        bounded_native = (
            request.enable_native_web_search
            and request.max_native_search_calls > 0
            and supports_bounded_native_web_search(request.adapter_kind)
        )
        search_calls = request.max_native_search_calls if bounded_native else 0
        search_input_reserve = (
            256 + search_calls * max(0, rate.native_search_input_tokens_per_call)
            if bounded_native
            else 0
        )
        # 1 token <= 1 UTF-8 byte in byte-fallback BPE tokenizers -> conservative upper bound.
        est_input_tokens = max(1, msg_bytes + tool_bytes + search_input_reserve)
        cache_write_reserve = est_input_tokens if request.adapter_kind == "anthropic-native" else 0
        return calculate_exact_cost_micros(
            rate=rate,
            input_tokens=est_input_tokens,
            output_tokens=request.max_output_tokens,
            native_search_calls=search_calls,
            cache_creation_input_tokens=cache_write_reserve,
        )

    async def complete(
        self,
        request: LlmRequest,
        *,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LlmResponse:
        """Dispatch provider-native request outside DB transactions (`max_retries = 0`)."""
        if is_cli_adapter_kind(request.adapter_kind):
            raise ServiceUnavailableError(
                "cli_llm_adapter_not_wired",
                f"Local CLI adapter '{request.adapter_kind}' requires a CLI-capable LlmGateway.",
                retryable=False,
            )
        rate = self._rate_for(request.model)
        _validate_reasoning_effort(request.reasoning_effort)
        if cancel_token is not None and cancel_token.is_cancelled:
            return _aborted_response()
        if not request.api_key:
            raise ServiceUnavailableError(
                "llm_api_key_missing",
                f"No active API key resolved for model '{request.model}'.",
                retryable=False,
            )
        partial_usage = PartialStreamUsage()
        usage_token = _ACTIVE_PARTIAL_USAGE.set(partial_usage)
        try:
            if request.adapter_kind == "anthropic-native":
                coro = self._call_anthropic(
                    request, rate, cancel_token=cancel_token, on_delta=on_delta
                )
            elif request.adapter_kind == "google-native":
                coro = self._call_google(
                    request, rate, cancel_token=cancel_token, on_delta=on_delta
                )
            else:
                coro = self._call_openai(
                    request, rate, cancel_token=cancel_token, on_delta=on_delta
                )
            try:
                resp = await _await_with_cancellation(
                    coro,
                    cancel_token=cancel_token,
                    rate=rate,
                    partial_usage=partial_usage,
                )
            except (
                httpx.HTTPError,
                OSError,
                TimeoutError,
                PayloadTooLargeError,
                ServiceUnavailableError,
            ):
                if partial_usage.has_usage():
                    return _aborted_response(rate=rate, partial_usage=partial_usage)
                raise
        finally:
            _ACTIVE_PARTIAL_USAGE.reset(usage_token)
        if resp.aborted:
            return resp
        if cancel_token is not None and cancel_token.is_cancelled:
            return LlmResponse(
                text="",
                tool_calls=(),
                input_tokens=resp.input_tokens,
                output_tokens=resp.output_tokens,
                cost_micros=resp.cost_micros,
                native_search_calls=resp.native_search_calls,
                provider_opaque_json=None,
                aborted=True,
            )
        return resp

    async def _post_json_bounded(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, object],
        error_prefix: str,
        adapter_kind: str,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> tuple[dict[str, object], bool]:
        """Stream provider HTTP response under strict byte cap; parse SSE live when streamed."""
        async with (
            httpx.AsyncClient(timeout=self._timeout) as client,
            client.stream("POST", url, headers=headers, json=payload) as resp,
        ):
            if resp.status_code >= 400:
                is_transient = resp.status_code in {408, 429} or resp.status_code >= 500
                raise ServiceUnavailableError(
                    "llm_upstream_transient" if is_transient else "llm_upstream_permanent",
                    f"{error_prefix} HTTP {resp.status_code}",
                    retryable=is_transient,
                    http_status=503 if is_transient else 502,
                )
            content_type = resp.headers.get("content-type", "").lower()
            if "text/event-stream" in content_type:
                try:
                    data = await consume_provider_sse_stream(
                        resp,
                        adapter_kind=adapter_kind,
                        max_bytes=self._max_response_bytes,
                        error_prefix=error_prefix,
                        cancel_token=cancel_token,
                        on_delta=on_delta,
                        partial_usage=_ACTIVE_PARTIAL_USAGE.get(),
                    )
                except StreamCancelledError as exc:
                    raise _CancelledDuringCallError from exc
                return data, True
            raw_len = resp.headers.get("content-length")
            if (
                raw_len is not None
                and raw_len.isdigit()
                and int(raw_len) > self._max_response_bytes
            ):
                raise PayloadTooLargeError(
                    "llm_response_too_large",
                    f"{error_prefix} response exceeds {self._max_response_bytes} bytes.",
                )
            buf = bytearray()
            async for chunk in resp.aiter_bytes(chunk_size=16_384):
                if cancel_token is not None and cancel_token.is_cancelled:
                    raise _CancelledDuringCallError
                if len(buf) + len(chunk) > self._max_response_bytes:
                    raise PayloadTooLargeError(
                        "llm_response_too_large",
                        f"{error_prefix} response exceeds {self._max_response_bytes} bytes.",
                    )
                buf.extend(chunk)
        try:
            parsed = json.loads(buf.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ServiceUnavailableError(
                "llm_invalid_json", f"{error_prefix} returned invalid JSON."
            ) from exc
        if not isinstance(parsed, dict):
            raise ServiceUnavailableError(
                "llm_invalid_json", f"{error_prefix} returned non-object JSON payload."
            )
        return parsed, False

    async def _call_openai(
        self,
        request: LlmRequest,
        rate: ModelRateCard,
        *,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LlmResponse:
        base = (
            request.base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
        ).rstrip("/")
        url = (
            f"{base}/responses"
            if request.adapter_kind == "openai-native"
            else f"{base}/chat/completions"
        )
        headers = {
            "Authorization": f"Bearer {request.api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, object]
        if request.adapter_kind == "openai-native":
            payload = _build_openai_responses_payload(request)
            if on_delta is not None:
                payload["stream"] = True
        else:
            payload = _build_openai_chat_payload(request)
            if on_delta is not None:
                payload["stream"] = True
                payload["stream_options"] = {"include_usage": True}
        data, streamed = await self._post_json_bounded(
            url=url,
            headers=headers,
            payload=payload,
            error_prefix="LLM",
            adapter_kind=request.adapter_kind,
            cancel_token=cancel_token,
            on_delta=on_delta,
        )
        is_aborted = data.get("_stream_aborted") is True or _is_openai_response_incomplete(data)
        in_tok, out_tok, cached_tok = _extract_openai_usage(
            data, require_authoritative=not is_aborted
        )
        search_calls = _count_openai_native_search_calls(data)
        cost_micros = calculate_exact_cost_micros(
            rate=rate,
            input_tokens=in_tok,
            output_tokens=out_tok,
            native_search_calls=search_calls,
            cached_input_tokens=cached_tok,
        )
        _record_partial_usage(
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cached_tok,
            native_search_calls=search_calls,
        )
        if is_aborted:
            return LlmResponse(
                text="",
                tool_calls=(),
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_micros=cost_micros,
                aborted=True,
                native_search_calls=search_calls,
            )
        try:
            text, calls, opaque_json = _parse_openai_output(data)
        except _MalformedToolArgumentsError:
            return LlmResponse(
                text="",
                tool_calls=(),
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_micros=cost_micros,
                aborted=True,
                native_search_calls=search_calls,
            )
        if (
            not streamed
            and on_delta is not None
            and text
            and (cancel_token is None or not cancel_token.is_cancelled)
        ):
            await on_delta(text)
        return LlmResponse(
            text=text,
            tool_calls=calls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_micros=cost_micros,
            provider_opaque_json=opaque_json,
            native_search_calls=search_calls,
        )

    async def _call_anthropic(
        self,
        request: LlmRequest,
        rate: ModelRateCard,
        *,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LlmResponse:
        base = (request.base_url or "https://api.anthropic.com/v1").rstrip("/")
        headers = {
            "x-api-key": str(request.api_key),
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload = _build_anthropic_payload(request)
        if on_delta is not None:
            payload["stream"] = True
        data, streamed = await self._post_json_bounded(
            url=f"{base}/messages",
            headers=headers,
            payload=payload,
            error_prefix="Anthropic",
            adapter_kind="anthropic-native",
            cancel_token=cancel_token,
            on_delta=on_delta,
        )
        is_aborted = data.get("_stream_aborted") is True or _is_anthropic_response_incomplete(data)
        in_tok, out_tok, cached_tok, cache_create_tok = _extract_anthropic_usage(
            data, require_authoritative=not is_aborted
        )
        search_calls = _count_anthropic_native_search_calls(data)
        cost_micros = calculate_exact_cost_micros(
            rate=rate,
            input_tokens=in_tok,
            output_tokens=out_tok,
            native_search_calls=search_calls,
            cached_input_tokens=cached_tok,
            cache_creation_input_tokens=cache_create_tok,
        )
        _record_partial_usage(
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cached_tok,
            cache_creation_input_tokens=cache_create_tok,
            native_search_calls=search_calls,
        )
        if is_aborted:
            return LlmResponse(
                text="",
                tool_calls=(),
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_micros=cost_micros,
                aborted=True,
                native_search_calls=search_calls,
            )
        try:
            text, calls = _parse_anthropic_output(data)
        except _MalformedToolArgumentsError:
            return LlmResponse(
                text="",
                tool_calls=(),
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_micros=cost_micros,
                aborted=True,
                native_search_calls=search_calls,
            )
        if (
            not streamed
            and on_delta is not None
            and text
            and (cancel_token is None or not cancel_token.is_cancelled)
        ):
            await on_delta(text)
        return LlmResponse(
            text=text,
            tool_calls=calls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_micros=cost_micros,
            native_search_calls=search_calls,
        )

    async def _call_google(
        self,
        request: LlmRequest,
        rate: ModelRateCard,
        *,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LlmResponse:
        base = (request.base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        url = (
            f"{base}/models/{request.model}:streamGenerateContent?alt=sse"
            if on_delta is not None
            else f"{base}/models/{request.model}:generateContent"
        )
        headers = {
            "x-goog-api-key": str(request.api_key),
            "Content-Type": "application/json",
        }
        payload = _build_google_payload(request)
        data, streamed = await self._post_json_bounded(
            url=url,
            headers=headers,
            payload=payload,
            error_prefix="Google",
            adapter_kind="google-native",
            cancel_token=cancel_token,
            on_delta=on_delta,
        )
        is_aborted = data.get("_stream_aborted") is True or _is_google_response_incomplete(data)
        in_tok, out_tok, cached_tok = _extract_google_usage(
            data, require_authoritative=not is_aborted
        )
        search_calls = _count_google_native_search_calls(data)
        cost_micros = calculate_exact_cost_micros(
            rate=rate,
            input_tokens=in_tok,
            output_tokens=out_tok,
            native_search_calls=search_calls,
            cached_input_tokens=cached_tok,
        )
        _record_partial_usage(
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cached_tok,
            native_search_calls=search_calls,
        )
        if is_aborted:
            return LlmResponse(
                text="",
                tool_calls=(),
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_micros=cost_micros,
                aborted=True,
                native_search_calls=search_calls,
            )
        try:
            text, calls, opaque_json = _parse_google_output(data)
        except _MalformedToolArgumentsError:
            return LlmResponse(
                text="",
                tool_calls=(),
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_micros=cost_micros,
                aborted=True,
                native_search_calls=search_calls,
            )
        if (
            not streamed
            and on_delta is not None
            and text
            and (cancel_token is None or not cancel_token.is_cancelled)
        ):
            await on_delta(text)
        return LlmResponse(
            text=text,
            tool_calls=calls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_micros=cost_micros,
            provider_opaque_json=opaque_json,
            native_search_calls=search_calls,
        )


_VALID_REASONING_EFFORTS: frozenset[str] = frozenset({"none", "low", "medium", "high"})
_GOOGLE_THINKING_BUDGET_BY_EFFORT: dict[str, int] = {
    "none": 0,
    "low": 1024,
    "medium": 4096,
    "high": 8192,
}


class _CancelledDuringCallError(Exception):
    """Internal control-flow signal when CancellationToken fires mid-request."""


_ACTIVE_PARTIAL_USAGE: contextvars.ContextVar[PartialStreamUsage | None] = contextvars.ContextVar(
    "_ACTIVE_PARTIAL_USAGE", default=None
)


def _record_partial_usage(
    *,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    native_search_calls: int = 0,
) -> None:
    partial = _ACTIVE_PARTIAL_USAGE.get()
    if partial is None:
        return
    partial.input_tokens = max(partial.input_tokens, input_tokens)
    partial.output_tokens = max(partial.output_tokens, output_tokens)
    partial.cached_input_tokens = max(partial.cached_input_tokens, cached_input_tokens)
    partial.cache_creation_input_tokens = max(
        partial.cache_creation_input_tokens, cache_creation_input_tokens
    )
    partial.native_search_calls = max(partial.native_search_calls, native_search_calls)


def _as_nonneg_int(val: object) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
        return val
    return None


def _extract_openai_usage(
    data: Mapping[str, object],
    *,
    require_authoritative: bool,
) -> tuple[int, int, int]:
    raw_usage = data.get("usage")
    if not isinstance(raw_usage, dict):
        if require_authoritative:
            raise ServiceUnavailableError(
                "llm_usage_missing", "LLM response omitted authoritative token usage."
            )
        return 0, 0, 0
    in_tok = _as_nonneg_int(raw_usage.get("input_tokens"))
    if in_tok is None:
        in_tok = _as_nonneg_int(raw_usage.get("prompt_tokens"))
    out_tok = _as_nonneg_int(raw_usage.get("output_tokens"))
    if out_tok is None:
        out_tok = _as_nonneg_int(raw_usage.get("completion_tokens"))
    if require_authoritative and (in_tok is None or out_tok is None):
        raise ServiceUnavailableError(
            "llm_usage_missing", "LLM response omitted authoritative token usage counts."
        )
    in_details = raw_usage.get("input_tokens_details") or raw_usage.get("prompt_tokens_details")
    cached_tok = (
        (_as_nonneg_int(in_details.get("cached_tokens")) or 0)
        if isinstance(in_details, dict)
        else 0
    )
    return in_tok or 0, out_tok or 0, cached_tok


def _extract_anthropic_usage(
    data: Mapping[str, object],
    *,
    require_authoritative: bool,
) -> tuple[int, int, int, int]:
    raw_usage = data.get("usage")
    if not isinstance(raw_usage, dict):
        if require_authoritative:
            raise ServiceUnavailableError(
                "llm_usage_missing", "Anthropic response omitted authoritative token usage."
            )
        return 0, 0, 0, 0
    uncached_in = _as_nonneg_int(raw_usage.get("input_tokens"))
    out_tok = _as_nonneg_int(raw_usage.get("output_tokens"))
    if require_authoritative and (uncached_in is None or out_tok is None):
        raise ServiceUnavailableError(
            "llm_usage_missing", "Anthropic response omitted authoritative token usage counts."
        )
    cached_tok = _as_nonneg_int(raw_usage.get("cache_read_input_tokens")) or 0
    cache_create_tok = _as_nonneg_int(raw_usage.get("cache_creation_input_tokens")) or 0
    return (
        (uncached_in or 0) + cached_tok + cache_create_tok,
        out_tok or 0,
        cached_tok,
        cache_create_tok,
    )


def _extract_google_usage(
    data: Mapping[str, object],
    *,
    require_authoritative: bool,
) -> tuple[int, int, int]:
    raw_meta = data.get("usageMetadata")
    in_tok = (
        _as_nonneg_int(raw_meta.get("promptTokenCount")) if isinstance(raw_meta, dict) else None
    )
    if not isinstance(raw_meta, dict) or in_tok is None:
        if require_authoritative:
            raise ServiceUnavailableError(
                "llm_usage_missing", "Google response omitted authoritative usageMetadata."
            )
        return 0, 0, 0
    cached_tok = _as_nonneg_int(raw_meta.get("cachedContentTokenCount")) or 0
    out_tok = (_as_nonneg_int(raw_meta.get("candidatesTokenCount")) or 0) + (
        _as_nonneg_int(raw_meta.get("thoughtsTokenCount")) or 0
    )
    return in_tok, out_tok, cached_tok


def _aborted_response(
    *,
    rate: ModelRateCard | None = None,
    partial_usage: PartialStreamUsage | None = None,
) -> LlmResponse:
    if rate is not None and partial_usage is not None:
        cost = calculate_exact_cost_micros(
            rate=rate,
            input_tokens=partial_usage.input_tokens,
            output_tokens=partial_usage.output_tokens,
            native_search_calls=partial_usage.native_search_calls,
            cached_input_tokens=partial_usage.cached_input_tokens,
            cache_creation_input_tokens=partial_usage.cache_creation_input_tokens,
        )
        return LlmResponse(
            text="",
            tool_calls=(),
            input_tokens=partial_usage.input_tokens,
            output_tokens=partial_usage.output_tokens,
            cost_micros=cost,
            native_search_calls=partial_usage.native_search_calls,
            aborted=True,
        )
    return LlmResponse(
        text="",
        tool_calls=(),
        input_tokens=0,
        output_tokens=0,
        cost_micros=0,
        aborted=True,
    )


def _validate_reasoning_effort(effort: str | None) -> str | None:
    if effort is None:
        return None
    norm = effort.strip().lower()
    if norm not in _VALID_REASONING_EFFORTS:
        raise ValidationError(
            "invalid_reasoning_effort",
            f"Unsupported reasoning_effort '{effort}'; expected one of "
            f"{sorted(_VALID_REASONING_EFFORTS)}.",
        )
    return norm


async def _await_with_cancellation(
    coro: Coroutine[object, object, LlmResponse],
    *,
    cancel_token: CancellationToken | None,
    rate: ModelRateCard | None = None,
    partial_usage: PartialStreamUsage | None = None,
) -> LlmResponse:
    if cancel_token is None:
        return await coro
    call_task: asyncio.Task[LlmResponse] = asyncio.create_task(coro)
    cancel_task: asyncio.Task[str] = asyncio.create_task(cancel_token.wait())
    try:
        done, pending = await asyncio.wait(
            {call_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if cancel_task in done and call_task not in done:
            return _aborted_response(rate=rate, partial_usage=partial_usage)
        try:
            return call_task.result()
        except _CancelledDuringCallError:
            return _aborted_response(rate=rate, partial_usage=partial_usage)
    finally:
        to_cancel = [t for t in (call_task, cancel_task) if not t.done()]
        for task in to_cancel:
            task.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)


class _MalformedToolArgumentsError(Exception):
    """Raised when an upstream provider emits truncated or non-object tool arguments."""


def _to_json_value(val: object) -> JsonValue:
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, (list, tuple)):
        return [_to_json_value(item) for item in val]
    if isinstance(val, Mapping):
        return {str(k): _to_json_value(v) for k, v in val.items()}
    return str(val)


def _normalize_json_mapping(raw: Mapping[str, object]) -> dict[str, JsonValue]:
    return {str(k): _to_json_value(v) for k, v in raw.items()}


def _safe_json_object(raw: object) -> dict[str, JsonValue]:
    if isinstance(raw, Mapping):
        return _normalize_json_mapping(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return _normalize_json_mapping(parsed)
    return {}


def _parse_tool_arguments(raw: object) -> dict[str, JsonValue]:
    """Strictly parse tool-call arguments as a JSON object; fail closed on truncation."""
    if isinstance(raw, Mapping):
        return _normalize_json_mapping(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise _MalformedToolArgumentsError("Malformed JSON in tool arguments.") from exc
        if isinstance(parsed, dict):
            return _normalize_json_mapping(parsed)
    raise _MalformedToolArgumentsError("Tool arguments must be a JSON object.")


def _extract_openai_opaque_output(raw_opaque: str | None) -> list[dict[str, object]] | None:
    if not raw_opaque:
        return None
    try:
        opaque = json.loads(raw_opaque)
    except json.JSONDecodeError:
        return None
    if (
        isinstance(opaque, dict)
        and opaque.get("adapter") == "openai-native"
        and isinstance(opaque.get("output"), list)
        and opaque["output"]
    ):
        items = [dict(item) for item in opaque["output"] if isinstance(item, dict)]
        return items or None
    return None


def _serialize_openai_responses_input(
    messages: Sequence[LlmMessage],
) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for m in messages:
        if m.role == "assistant":
            replayed = _extract_openai_opaque_output(m.provider_opaque_json)
            if replayed is not None:
                items.extend(replayed)
                continue
            if m.content:
                items.append({"role": "assistant", "content": m.content})
            items.extend(
                {
                    "type": "function_call",
                    "call_id": tc.tool_call_id,
                    "name": tc.name,
                    "arguments": canonical_json_dumps(tc.arguments),
                }
                for tc in m.tool_calls
            )
        elif m.role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": m.tool_call_id or "",
                    "output": m.content,
                }
            )
        else:
            items.append({"role": m.role, "content": m.content})
    return items


def _build_openai_responses_payload(request: LlmRequest) -> dict[str, object]:
    use_native_search = request.enable_native_web_search and request.max_native_search_calls > 0
    tools: list[dict[str, object]] = [
        {
            "type": "function",
            "name": t.name,
            "description": t.description,
            "parameters": _normalize_json_mapping(t.input_schema),
        }
        for t in request.tools
        if not (use_native_search and t.name == "web_search")
    ]
    payload: dict[str, object] = {
        "model": request.model,
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "max_output_tokens": request.max_output_tokens,
        "input": _serialize_openai_responses_input(request.messages),
        "tools": tools,
    }
    if use_native_search:
        tools.append({"type": "web_search_preview"})
        payload["max_tool_calls"] = request.max_native_search_calls
    effort = _validate_reasoning_effort(request.reasoning_effort)
    if effort is not None and effort != "none":
        payload["reasoning"] = {"effort": effort}
    return payload


def _serialize_openai_chat_messages(
    messages: Sequence[LlmMessage],
) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for m in messages:
        if m.role == "assistant":
            msg: dict[str, object] = {
                "role": "assistant",
                "content": m.content if (m.content or not m.tool_calls) else None,
            }
            if m.tool_calls:
                msg["tool_calls"] = [
                    {
                        "id": tc.tool_call_id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": canonical_json_dumps(tc.arguments),
                        },
                    }
                    for tc in m.tool_calls
                ]
            out.append(msg)
        elif m.role == "tool":
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": m.tool_call_id or "",
                    "content": m.content,
                }
            )
        else:
            out.append({"role": m.role, "content": m.content})
    return out


def _build_openai_chat_payload(request: LlmRequest) -> dict[str, object]:
    payload: dict[str, object] = {
        "model": request.model,
        "max_tokens": request.max_output_tokens,
        "messages": _serialize_openai_chat_messages(request.messages),
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": _normalize_json_mapping(t.input_schema),
                },
            }
            for t in request.tools
        ],
    }
    effort = _validate_reasoning_effort(request.reasoning_effort)
    if effort is not None and effort != "none":
        payload["reasoning_effort"] = effort
    return payload


def _append_anthropic_turn(
    conv: list[dict[str, object]],
    role: str,
    blocks: list[dict[str, object]],
) -> None:
    if conv and conv[-1]["role"] == role:
        prev_content = conv[-1]["content"]
        if isinstance(prev_content, list):
            prev_content.extend(blocks)
            return
        conv[-1]["content"] = [{"type": "text", "text": str(prev_content)}, *blocks]
        return
    conv.append({"role": role, "content": blocks})


def _build_anthropic_payload(request: LlmRequest) -> dict[str, object]:
    sys_parts: list[str] = []
    conv: list[dict[str, object]] = []
    for m in request.messages:
        if m.role == "system":
            sys_parts.append(m.content)
        elif m.role == "assistant":
            blocks: list[dict[str, object]] = []
            if m.content:
                blocks.append({"type": "text", "text": m.content})
            blocks.extend(
                {
                    "type": "tool_use",
                    "id": tc.tool_call_id,
                    "name": tc.name,
                    "input": _normalize_json_mapping(tc.arguments),
                }
                for tc in m.tool_calls
            )
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            _append_anthropic_turn(conv, "assistant", blocks)
        elif m.role == "tool":
            _append_anthropic_turn(
                conv,
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": m.tool_call_id or "",
                        "content": m.content,
                    }
                ],
            )
        else:
            _append_anthropic_turn(conv, "user", [{"type": "text", "text": m.content}])

    payload: dict[str, object] = {
        "model": request.model,
        "max_tokens": request.max_output_tokens,
        "system": "\n\n".join(sys_parts),
        "messages": conv,
    }
    use_native_search = request.enable_native_web_search and request.max_native_search_calls > 0
    tools_list: list[dict[str, object]] = [
        {
            "name": t.name,
            "description": t.description,
            "input_schema": _normalize_json_mapping(t.input_schema),
        }
        for t in request.tools
        if not (use_native_search and t.name == "web_search")
    ]
    if use_native_search:
        tools_list.append(
            {
                "type": "web_search_20250305",
                "name": "web_search",
                "max_uses": request.max_native_search_calls,
            }
        )
    if tools_list:
        payload["tools"] = tools_list
    effort = _validate_reasoning_effort(request.reasoning_effort)
    if effort is not None and effort != "none":
        payload["output_config"] = {"effort": effort}
    return payload


def _parse_anthropic_output(data: Mapping[str, object]) -> tuple[str, tuple[LlmToolCall, ...]]:
    text_parts: list[str] = []
    calls: list[LlmToolCall] = []
    blocks = data.get("content")
    if isinstance(blocks, list):
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and isinstance(block.get("text"), str):
                text_parts.append(str(block["text"]))
            elif btype == "tool_use":
                calls.append(
                    LlmToolCall(
                        tool_call_id=str(block.get("id", "")),
                        name=str(block.get("name", "")),
                        arguments=_parse_tool_arguments(block.get("input")),
                    )
                )
    return "".join(text_parts), tuple(calls)


def _append_google_turn(
    contents: list[dict[str, object]],
    role: str,
    parts: list[dict[str, object]],
) -> None:
    if contents and contents[-1]["role"] == role:
        prev_parts = contents[-1]["parts"]
        if isinstance(prev_parts, list):
            prev_parts.extend(parts)
            return
    contents.append({"role": role, "parts": parts})


def _extract_google_opaque_parts(
    raw_opaque: str | None,
    call_id_to_name: dict[str, str],
) -> list[dict[str, object]] | None:
    if not raw_opaque:
        return None
    try:
        opaque = json.loads(raw_opaque)
    except json.JSONDecodeError:
        return None
    if not (
        isinstance(opaque, dict)
        and opaque.get("adapter") == "google-native"
        and isinstance(opaque.get("parts"), list)
        and opaque["parts"]
    ):
        return None
    replayed: list[dict[str, object]] = []
    for idx, part in enumerate(opaque["parts"]):
        if not isinstance(part, dict):
            continue
        fc = part.get("functionCall")
        if isinstance(fc, dict):
            cid = str(fc.get("id") or f"google_call_{idx}")
            call_id_to_name[cid] = str(fc.get("name", ""))
        replayed.append(dict(part))
    return replayed or None


def _google_assistant_parts(
    m: LlmMessage,
    call_id_to_name: dict[str, str],
) -> list[dict[str, object]]:
    replayed = _extract_google_opaque_parts(m.provider_opaque_json, call_id_to_name)
    if replayed is not None:
        return replayed
    parts: list[dict[str, object]] = []
    if m.content:
        parts.append({"text": m.content})
    for tc in m.tool_calls:
        call_id_to_name[tc.tool_call_id] = tc.name
        fc_obj: dict[str, object] = {
            "name": tc.name,
            "args": _normalize_json_mapping(tc.arguments),
        }
        if tc.tool_call_id:
            fc_obj["id"] = tc.tool_call_id
        parts.append({"functionCall": fc_obj})
    return parts or [{"text": ""}]


def _google_tool_part(
    m: LlmMessage,
    call_id_to_name: Mapping[str, str],
) -> dict[str, object]:
    parsed = _safe_json_object(m.content)
    response_body: Mapping[str, object] = parsed if parsed else {"output": m.content}
    fn_name = call_id_to_name.get(m.tool_call_id or "", "")
    if not fn_name and isinstance(parsed.get("tool"), str):
        fn_name = str(parsed["tool"])
    fr: dict[str, object] = {
        "name": fn_name or "tool_result",
        "response": response_body,
    }
    if m.tool_call_id:
        fr["id"] = m.tool_call_id
    return {"functionResponse": fr}


def _build_google_payload(request: LlmRequest) -> dict[str, object]:
    sys_parts: list[str] = []
    contents: list[dict[str, object]] = []
    call_id_to_name: dict[str, str] = {}
    for m in request.messages:
        if m.role == "system":
            sys_parts.append(m.content)
        elif m.role == "assistant":
            _append_google_turn(contents, "model", _google_assistant_parts(m, call_id_to_name))
        elif m.role == "tool":
            _append_google_turn(contents, "user", [_google_tool_part(m, call_id_to_name)])
        else:
            _append_google_turn(contents, "user", [{"text": m.content}])

    gen_cfg: dict[str, object] = {"maxOutputTokens": request.max_output_tokens}
    effort = _validate_reasoning_effort(request.reasoning_effort)
    if effort is not None:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": _GOOGLE_THINKING_BUDGET_BY_EFFORT[effort]}
    payload: dict[str, object] = {
        "contents": contents,
        "generationConfig": gen_cfg,
    }
    if sys_parts:
        payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(sys_parts)}]}
    google_tools: list[dict[str, object]] = []
    if request.tools:
        google_tools.append(
            {
                "functionDeclarations": [
                    {
                        "name": t.name,
                        "description": t.description,
                        "parameters": _normalize_json_mapping(t.input_schema),
                    }
                    for t in request.tools
                ]
            }
        )
    # Gemini `googleSearch` grounding does not enforce a server-side per-request query cap,
    # so omit unbounded native grounding and rely on the metered `web_search` function tool.
    if google_tools:
        payload["tools"] = google_tools
    return payload


def _parse_google_output(
    data: Mapping[str, object],
) -> tuple[str, tuple[LlmToolCall, ...], str | None]:
    text_parts: list[str] = []
    calls: list[LlmToolCall] = []
    opaque_parts: list[dict[str, object]] = []
    candidates = data.get("candidates")
    if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
        content = candidates[0].get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if isinstance(parts, list):
            for idx, part in enumerate(parts):
                if not isinstance(part, dict):
                    continue
                opaque_parts.append(part)
                if isinstance(part.get("text"), str) and not part.get("thought"):
                    text_parts.append(str(part["text"]))
                fc = part.get("functionCall")
                if isinstance(fc, dict):
                    calls.append(
                        LlmToolCall(
                            tool_call_id=str(fc.get("id") or f"google_call_{idx}"),
                            name=str(fc.get("name", "")),
                            arguments=_parse_tool_arguments(fc.get("args")),
                        )
                    )
    opaque_json = (
        json.dumps({"adapter": "google-native", "parts": opaque_parts}, separators=(",", ":"))
        if opaque_parts
        else None
    )
    return "".join(text_parts), tuple(calls), opaque_json


def _parse_chat_choices(
    choices: list[object],
) -> tuple[str, tuple[LlmToolCall, ...], str | None]:
    text_parts: list[str] = []
    calls: list[LlmToolCall] = []
    first = choices[0]
    msg = first.get("message", {}) if isinstance(first, dict) else {}
    if not isinstance(msg, dict):
        return "", (), None
    if isinstance(msg.get("content"), str) and msg["content"]:
        text_parts.append(msg["content"])
    if isinstance(msg.get("refusal"), str) and msg["refusal"]:
        text_parts.append(msg["refusal"])
    for tc in msg.get("tool_calls") or ():
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function", {})
        args_raw = fn.get("arguments") if isinstance(fn, dict) else None
        calls.append(
            LlmToolCall(
                tool_call_id=str(tc.get("id", "")),
                name=str(fn.get("name", "")) if isinstance(fn, dict) else "",
                arguments=_parse_tool_arguments(args_raw),
            ),
        )
    return "".join(text_parts), tuple(calls), None


def _extract_responses_message_parts(item: Mapping[str, object]) -> list[str]:
    parts: list[str] = []
    raw_content = item.get("content")
    if not isinstance(raw_content, list):
        return parts
    for part in raw_content:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str) and part["text"]:
            parts.append(part["text"])
        elif isinstance(part.get("refusal"), str) and part["refusal"]:
            parts.append(part["refusal"])
    return parts


def _parse_responses_items(
    data: Mapping[str, object],
) -> tuple[str, tuple[LlmToolCall, ...], str | None]:
    text_parts: list[str] = []
    calls: list[LlmToolCall] = []
    opaque_items: list[dict[str, object]] = []
    has_reasoning = False
    output_items = data.get("output")
    if isinstance(output_items, list):
        for item in output_items:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "reasoning":
                has_reasoning = True
                opaque_items.append(item)
            elif item_type == "function_call":
                opaque_items.append(item)
                calls.append(
                    LlmToolCall(
                        tool_call_id=str(item.get("call_id") or item.get("id") or ""),
                        name=str(item.get("name", "")),
                        arguments=_parse_tool_arguments(item.get("arguments")),
                    ),
                )
            elif item_type == "message":
                opaque_items.append(item)
                text_parts.extend(_extract_responses_message_parts(item))
    if not text_parts and isinstance(data.get("output_text"), str):
        text_parts.append(str(data["output_text"]))
    opaque_json = (
        json.dumps({"adapter": "openai-native", "output": opaque_items}, separators=(",", ":"))
        if has_reasoning and opaque_items
        else None
    )
    return "".join(text_parts), tuple(calls), opaque_json


def _parse_openai_output(
    data: Mapping[str, object],
) -> tuple[str, tuple[LlmToolCall, ...], str | None]:
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        return _parse_chat_choices(choices)
    return _parse_responses_items(data)


def _observed_search_floor(data: Mapping[str, object]) -> int:
    raw = data.get("_observed_search_calls")
    observed = max(0, raw) if isinstance(raw, int) and not isinstance(raw, bool) else 0
    active = _ACTIVE_PARTIAL_USAGE.get()
    return max(observed, active.native_search_calls if active is not None else 0)


def _has_incomplete_openai_function_call(output_items: object) -> bool:
    if not isinstance(output_items, list):
        return False
    return any(
        isinstance(item, dict)
        and item.get("type") == "function_call"
        and isinstance(item.get("status"), str)
        and item["status"] != "completed"
        for item in output_items
    )


_ALLOWED_CHAT_TOOL_FINISH_REASONS: frozenset[str] = frozenset(
    {"stop", "tool_calls", "function_call"}
)
_ALLOWED_ANTHROPIC_TOOL_STOP_REASONS: frozenset[str] = frozenset(
    {"end_turn", "tool_use", "stop_sequence"}
)
_ALLOWED_GOOGLE_TOOL_FINISH_REASONS: frozenset[str] = frozenset(
    {"STOP", "FINISH_REASON_UNSPECIFIED"}
)


def _is_openai_response_incomplete(data: Mapping[str, object]) -> bool:
    """Return True if OpenAI Responses or Chat Completions indicates an incomplete/filtered turn."""
    status = data.get("status")
    if isinstance(status, str) and status in {"incomplete", "failed", "cancelled"}:
        return True
    if _has_incomplete_openai_function_call(data.get("output")):
        return True
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        msg = choices[0].get("message")
        finish_reason = choices[0].get("finish_reason")
        if (
            finish_reason is not None
            and finish_reason not in _ALLOWED_CHAT_TOOL_FINISH_REASONS
            and isinstance(msg, dict)
            and msg.get("tool_calls")
        ):
            return True
    return False


def _is_anthropic_response_incomplete(data: Mapping[str, object]) -> bool:
    """Return True if Anthropic paused a search turn or stopped abnormally with tool_use blocks."""
    stop_reason = data.get("stop_reason")
    if stop_reason == "pause_turn":
        return True
    if stop_reason is None or stop_reason in _ALLOWED_ANTHROPIC_TOOL_STOP_REASONS:
        return False
    blocks = data.get("content")
    return isinstance(blocks, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks
    )


def _is_google_response_incomplete(data: Mapping[str, object]) -> bool:
    """Return True if Google stopped with a truncated, malformed, or filtered tool-call reason."""
    cands = data.get("candidates")
    if not isinstance(cands, list) or not cands or not isinstance(cands[0], dict):
        return False
    reason = cands[0].get("finishReason")
    if reason in {"MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL"}:
        return True
    if reason is None or reason in _ALLOWED_GOOGLE_TOOL_FINISH_REASONS:
        return False
    content = cands[0].get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    return isinstance(parts, list) and any(
        isinstance(p, dict) and p.get("functionCall") is not None for p in parts
    )


def _count_openai_native_search_calls(data: Mapping[str, object]) -> int:
    output_items = data.get("output")
    counted = (
        sum(
            1
            for item in output_items
            if isinstance(item, dict) and item.get("type") == "web_search_call"
        )
        if isinstance(output_items, list)
        else 0
    )
    return max(counted, _observed_search_floor(data))


def _count_anthropic_native_search_calls(data: Mapping[str, object]) -> int:
    floor = _observed_search_floor(data)
    usage = data.get("usage")
    if isinstance(usage, dict):
        srv = usage.get("server_tool_use")
        if isinstance(srv, dict) and isinstance(srv.get("web_search_requests"), int):
            return max(floor, 0, int(srv["web_search_requests"]))
    blocks = data.get("content")
    if not isinstance(blocks, list):
        return floor
    counted = sum(
        1
        for b in blocks
        if isinstance(b, dict)
        and b.get("type") == "server_tool_use"
        and b.get("name") == "web_search"
    )
    return max(counted, floor)


def _count_google_native_search_calls(data: Mapping[str, object]) -> int:
    floor = _observed_search_floor(data)
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        return floor
    grounding = candidates[0].get("groundingMetadata")
    if not isinstance(grounding, dict):
        return floor
    queries = grounding.get("webSearchQueries")
    return max(len(queries) if isinstance(queries, list) else 0, floor)
