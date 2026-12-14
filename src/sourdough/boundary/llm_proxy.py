"""Host-side BYOK/ZDR streaming `LlmBudgetProxy` with rate cards, model pinning, and 0ms pause."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import pathlib
import re
import secrets
import threading
import time
import urllib.parse
import zlib
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Annotated, Final, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from sourdough.boundary.db import DatabaseError
from sourdough.boundary.secrets import REDACTED_TOKEN, SecretScrubber
from sourdough.kernel.errors import (
    AuthError,
    BadGatewayError,
    ForbiddenError,
    GatewayTimeoutError,
    PayloadTooLargeError,
    PolicyDeniedError,
    SourdoughError,
    ValidationError,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping

    from sourdough.kernel.ports import SecretStore

ProviderName = Literal["openai", "anthropic", "google"]
MODEL_RATES_PATH: Final[pathlib.Path] = pathlib.Path(__file__).with_name("model_rates.json")
_MODEL_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}\Z")
_PositiveInt = Annotated[int, Field(ge=1)]
_RateMultiplier = Annotated[int, Field(ge=10)]


@dataclass(frozen=True, slots=True)
class ModelRate:
    """Exact integer USD micro-units per 1,000,000 tokens (+ optional long-context tier)."""

    input_micros_per_1m: int
    cached_input_micros_per_1m: int
    cache_creation_input_micros_per_1m: int
    output_micros_per_1m: int
    cache_creation_1h_input_micros_per_1m: int | None = None
    long_context: tuple[int, int, int, int] | None = None


class _ModelRateSchema(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    input_micros_per_1m: int = Field(ge=0)
    cached_input_micros_per_1m: int = Field(ge=0)
    cache_creation_input_micros_per_1m: int = Field(ge=0)
    output_micros_per_1m: int = Field(ge=0)
    cache_creation_1h_input_micros_per_1m: int | None = Field(default=None, ge=0)
    long_context: tuple[_PositiveInt, _RateMultiplier, _RateMultiplier, _RateMultiplier] | None = (
        None
    )


def _load_default_model_rates() -> dict[str, ModelRate]:
    parsed = TypeAdapter(dict[str, _ModelRateSchema]).validate_json(
        MODEL_RATES_PATH.read_text(encoding="utf-8")
    )
    if not parsed:
        raise ValueError("model_rates.json must contain at least one model rate.")
    for name in parsed:
        if not _MODEL_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid model name in model_rates.json: {name!r}")
    return {
        name: ModelRate(
            input_micros_per_1m=r.input_micros_per_1m,
            cached_input_micros_per_1m=r.cached_input_micros_per_1m,
            cache_creation_input_micros_per_1m=r.cache_creation_input_micros_per_1m,
            output_micros_per_1m=r.output_micros_per_1m,
            cache_creation_1h_input_micros_per_1m=r.cache_creation_1h_input_micros_per_1m,
            long_context=r.long_context,
        )
        for name, r in parsed.items()
    }


DEFAULT_MODEL_RATES: Final[Mapping[str, ModelRate]] = _load_default_model_rates()

_PROVIDER_DEFAULT_BASE_URLS: Final[Mapping[ProviderName, str]] = {
    "openai": "https://api.openai.com",
    "anthropic": "https://api.anthropic.com",
    "google": "https://generativelanguage.googleapis.com",
}
_OPENAI_ALLOWED_PATHS: Final[frozenset[str]] = frozenset({"/v1/responses", "/v1/chat/completions"})
_ANTHROPIC_ALLOWED_PATHS: Final[frozenset[str]] = frozenset({"/v1/messages"})
_GOOGLE_MODEL_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"^/v1(?:beta)?/models/([A-Za-z0-9._-]+):(generateContent|streamGenerateContent)\Z"
)
_HEX_64_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}\Z")
_COMMON_ALLOW_HEADERS: Final[frozenset[str]] = frozenset({"accept", "user-agent"})
_ANTHROPIC_ALLOW_HEADERS: Final[frozenset[str]] = frozenset(
    {"accept", "user-agent", "anthropic-version", "anthropic-beta"}
)
_ALLOWED_ANTHROPIC_BETAS: Final[frozenset[str]] = frozenset(
    (
        "prompt-caching-2024-07-31",
        "extended-cache-ttl-2025-04-11",
        "interleaved-thinking-2025-05-14",
        "fine-grained-tool-streaming-2025-05-14",
        "token-efficient-tools-2025-02-19",
        "output-128k-2025-02-19",
        "claude-code-20250219",
        "effort-2025-11-24",
        "structured-outputs-2025-11-13",
    )
)
_DENIED_HOSTED_PAYLOAD_KEYS: Final[frozenset[str]] = frozenset(
    ("web_search_options", "mcp_servers", "container", "cachedContent", "cached_content")
)
_MAX_CALLER_HEADERS: Final[int] = 32
_MAX_HEADER_VAL_LEN: Final[int] = 1024
_MAX_REQUEST_BYTES: Final[int] = 10 * 1024 * 1024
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
class ProxyUsage:
    """Exact or partial integer usage metered directly by `LlmBudgetProxy`."""

    input_tokens: int
    cached_input_tokens: int
    cache_creation_input_tokens: int
    output_tokens: int
    cost_micros: int
    cost_basis: Literal["exact_proxy", "partial_proxy"] = "exact_proxy"
    cache_creation_1h_input_tokens: int = 0


@dataclass(frozen=True, slots=True)
class UsageCounts:
    """Normalized integer token counts extracted from OpenAI, Anthropic, or Google payloads."""

    inp: int
    crd: int
    cw: int
    c1h: int
    out: int
    bd: bool = False
    unk: bool = False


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


def _is_data_uri(val: object) -> bool:
    return isinstance(val, str) and val.strip().lower().startswith("data:")


def _dicts(node: object) -> list[dict[str, object]]:
    if isinstance(node, list):
        return [x for x in node if isinstance(x, dict)]
    return [node] if isinstance(node, dict) else []


def _reject_openai_remote_urls(node: object) -> None:
    for d in _dicts(node):
        if d.get("file_url") is not None:
            raise PolicyDeniedError("remote_content_url_denied", "Remote file_url is denied.")
        for k in ("image_url", "audio_url", "video_url"):
            v = d.get(k)
            raw = v.get("url") if isinstance(v, dict) else v
            if v is not None and not _is_data_uri(raw):
                raise PolicyDeniedError("remote_content_url_denied", f"Remote {k} is denied.")
        url = d.get("url")
        if (
            d.get("type") in {"image_url", "input_image", "input_file", "input_audio", "file"}
            and url is not None
            and not _is_data_uri(url)
        ):
            raise PolicyDeniedError("remote_content_url_denied", "Remote url is denied.")
        _reject_openai_remote_urls(d.get("content"))
        _reject_openai_remote_urls(d.get("output"))


def _reject_anthropic_remote_urls(node: object) -> None:
    for d in _dicts(node):
        src = d.get("source")
        if isinstance(src, dict) and (src.get("type") == "url" or src.get("url") is not None):
            raise PolicyDeniedError("remote_content_url_denied", "Anthropic URL source denied.")
        if d.get("type") in {"image", "document", "url"} and d.get("url") is not None:
            raise PolicyDeniedError("remote_content_url_denied", "Anthropic remote url denied.")
        _reject_anthropic_remote_urls(d.get("content"))


def _reject_google_remote_urls(node: object) -> None:
    for d in _dicts(node):
        if d.get("fileData") is not None or d.get("file_data") is not None:
            raise PolicyDeniedError("remote_content_url_denied", "Gemini fileData is denied.")
        _reject_google_remote_urls(d.get("parts"))
        if isinstance(fr := (d.get("functionResponse") or d.get("function_response")), dict):
            _reject_google_remote_urls(fr.get("parts"))


def _reject_remote_content_urls(provider: ProviderName, payload: dict[str, object]) -> None:
    if provider == "openai":
        _reject_openai_remote_urls(payload.get("input"))
        _reject_openai_remote_urls(payload.get("messages"))
    elif provider == "anthropic":
        _reject_anthropic_remote_urls(payload.get("system"))
        _reject_anthropic_remote_urls(payload.get("messages"))
    else:
        for k in ("contents", "systemInstruction", "system_instruction"):
            _reject_google_remote_urls(payload.get(k))


def _nonneg_int(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _reject_non_finite(token: str) -> object:
    raise ValueError(f"Non-finite JSON constant rejected: {token}")


def compute_token_cost_micros(
    *,
    model: str,
    input_tokens: int,
    cached_input_tokens: int,
    output_tokens: int,
    cache_creation_input_tokens: int = 0,
    cache_creation_1h_input_tokens: int = 0,
    rate_cards: Mapping[str, ModelRate] | None = None,
) -> int:
    """Compute exact ceiling integer USD micro-units; fail closed on unpriced models."""
    rate = (rate_cards if rate_cards is not None else DEFAULT_MODEL_RATES).get(model)
    if rate is None:
        raise PolicyDeniedError("unpriced_model", f"Model {model!r} is missing from rate card.")
    inp = max(0, input_tokens)
    cached = min(max(0, cached_input_tokens), inp)
    created = min(max(0, cache_creation_input_tokens, cache_creation_1h_input_tokens), inp - cached)
    c1h = min(max(0, cache_creation_1h_input_tokens), created)
    r1h = rate.cache_creation_1h_input_micros_per_1m
    in_r, cached_r, c5_r = (
        rate.input_micros_per_1m,
        rate.cached_input_micros_per_1m,
        rate.cache_creation_input_micros_per_1m,
    )
    c1h_r, out_r = (r1h if r1h is not None else in_r * 2), rate.output_micros_per_1m
    if rate.long_context is not None and inp > rate.long_context[0]:
        _, in_m, out_m, c_m = rate.long_context
        in_r, cached_r = (in_r * in_m) // 10, (cached_r * c_m) // 10
        c5_r, c1h_r, out_r = (c5_r * in_m) // 10, (c1h_r * in_m) // 10, (out_r * out_m) // 10
    num = (
        (inp - cached - created) * in_r
        + cached * cached_r
        + (created - c1h) * c5_r
        + c1h * c1h_r
        + max(0, output_tokens) * out_r
    )
    return (num + 999_999) // 1_000_000


def _validate_base_url(raw_url: str) -> str:
    p = urllib.parse.urlsplit(raw_url.strip())
    bad = (
        p.scheme not in {"http", "https"}
        or not p.hostname
        or p.username is not None
        or p.password is not None
        or p.path not in {"", "/"}
        or p.query
        or p.fragment
    )
    if bad:
        raise ValidationError("invalid_upstream_url", f"Invalid upstream base URL: {raw_url!r}")
    return f"{p.scheme}://{p.netloc}"


def _validate_google_path(decoded: str, query_part: str, pinned_model: str) -> tuple[str, str]:
    match = _GOOGLE_MODEL_PATH_RE.fullmatch(decoded)
    if match is None:
        raise PolicyDeniedError("llm_path_denied", f"Google proxy path denied: {decoded}")
    if match.group(1) != pinned_model:
        raise PolicyDeniedError("model_pin_violation", f"{match.group(1)!r} != {pinned_model!r}.")
    if (
        match.group(2) == "streamGenerateContent"
        and query_part
        and any(k == "alt" and v == "sse" for k, v in urllib.parse.parse_qsl(query_part))
    ):
        return decoded, "alt=sse"
    return decoded, ""


def validate_inference_path(
    provider: ProviderName, raw_path: str, pinned_model: str
) -> tuple[str, str]:
    """Fail-closed inference-only path validator returning `(clean_path, clean_query)`."""
    if any(c.isspace() or ord(c) < 32 or c == "#" for c in raw_path):
        raise ValidationError("invalid_inference_path", "Control chars or fragment rejected.")
    path_part, _, query_part = raw_path.partition("?")
    decoded = urllib.parse.unquote(path_part)
    if "\x00" in decoded or "\\" in decoded or ".." in decoded.split("/"):
        raise ValidationError("invalid_inference_path", "Traversal rejected in LLM proxy path.")
    decoded = decoded if decoded.startswith("/") else f"/{decoded}"
    if provider == "google":
        return _validate_google_path(decoded, query_part, pinned_model)
    allowed = (
        _OPENAI_ALLOWED_PATHS
        if provider == "openai"
        else _ANTHROPIC_ALLOWED_PATHS
        if provider == "anthropic"
        else None
    )
    if allowed is None:
        raise ValidationError("invalid_provider", f"Unsupported LLM provider: {provider!r}")
    if decoded not in allowed:
        raise PolicyDeniedError("llm_path_denied", f"{provider} proxy path denied: {decoded}")
    return decoded, ""


def _extract_anthropic_usage(usage: Mapping[str, object]) -> UsageCounts | None:
    u_in = _nonneg_int(usage.get("input_tokens"))
    c_read = _nonneg_int(usage.get("cache_read_input_tokens"))
    c_write = _nonneg_int(usage.get("cache_creation_input_tokens"))
    u_out = _nonneg_int(usage.get("output_tokens"))
    cc = usage.get("cache_creation")
    saw_breakdown, saw_unknown, c_write_total, c_write_1h = (
        isinstance(cc, dict),
        False,
        c_write or 0,
        0,
    )
    if isinstance(cc, dict):
        k5 = _nonneg_int(cc.get("ephemeral_5m_input_tokens")) or 0
        k1h = _nonneg_int(cc.get("ephemeral_1h_input_tokens")) or 0
        for k, v in cc.items():
            if k not in {"ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"}:
                extra = _nonneg_int(v)
                saw_unknown = saw_unknown or (extra is None or extra > 0)
        c_write_total = max(c_write_total, k5 + k1h)
        if c_write_total > k5 + k1h:
            k1h += c_write_total - k5 - k1h
            saw_unknown = True
        c_write_1h = k1h
    if u_in is None and c_read is None and c_write is None and u_out is None and not saw_breakdown:
        return None
    t_in = (u_in or 0) + (c_read or 0) + c_write_total
    return UsageCounts(
        t_in, c_read or 0, c_write_total, c_write_1h, u_out or 0, saw_breakdown, saw_unknown
    )


def _first_nonneg_int(mapping: Mapping[str, object], *keys: str) -> int | None:
    for key in keys:
        val = _nonneg_int(mapping.get(key))
        if val is not None:
            return val
    return None


def _extract_openai_usage(usage: Mapping[str, object]) -> UsageCounts | None:
    inp = _first_nonneg_int(usage, "input_tokens", "prompt_tokens")
    out = _first_nonneg_int(usage, "output_tokens", "completion_tokens")
    cached = _nonneg_int(usage.get("cached_input_tokens"))
    if cached is None:
        details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
        cached = _nonneg_int(details.get("cached_tokens")) if isinstance(details, dict) else None
    if inp is None and cached is None and out is None:
        return None
    t_in = max(inp or 0, cached or 0)
    return UsageCounts(t_in, min(cached or 0, t_in), 0, 0, out or 0)


def _extract_google_usage(meta: Mapping[str, object]) -> UsageCounts | None:
    inp = _first_nonneg_int(meta, "promptTokenCount", "input_tokens", "prompt_tokens")
    cached = _first_nonneg_int(meta, "cachedContentTokenCount", "cached_input_tokens", "cached")
    out = _first_nonneg_int(meta, "candidatesTokenCount", "output_tokens", "completion_tokens")
    thoughts = _first_nonneg_int(
        meta, "thoughtsTokenCount", "thoughts_tokens", "thinking_tokens", "thoughts"
    )
    if thoughts is None:
        total_tok = _first_nonneg_int(meta, "totalTokenCount", "total_tokens")
        if total_tok is not None and inp is not None and out is not None and total_tok > inp + out:
            thoughts = total_tok - inp - out
    if inp is None and cached is None and out is None and thoughts is None:
        return None
    t_in = inp or 0
    return UsageCounts(t_in, min(cached or 0, t_in), 0, 0, (out or 0) + (thoughts or 0))


def extract_usage_counts(provider: ProviderName, usage: Mapping[str, object]) -> UsageCounts | None:
    """Normalize provider-specific token usage dicts into integer `UsageCounts`."""
    if provider == "anthropic":
        return _extract_anthropic_usage(usage)
    if provider == "google":
        return _extract_google_usage(usage)
    return _extract_openai_usage(usage)


def _extract_usage_from_obj(provider: ProviderName, payload: object) -> UsageCounts | None:
    if not isinstance(payload, dict):
        return None
    if provider == "google":
        meta = payload.get("usageMetadata")
        return _extract_google_usage(meta) if isinstance(meta, dict) else None
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        nested = payload.get("response") or payload.get("message")
        usage = nested.get("usage") if isinstance(nested, dict) else None
    return extract_usage_counts(provider, usage) if isinstance(usage, dict) else None


def _merge_usage(a: UsageCounts | None, b: UsageCounts | None) -> UsageCounts | None:
    if a is None or b is None:
        return a or b
    return UsageCounts(
        max(a.inp, b.inp),
        max(a.crd, b.crd),
        max(a.cw, b.cw),
        max(a.c1h, b.c1h),
        max(a.out, b.out),
        a.bd or b.bd,
        a.unk or b.unk,
    )


def _parse_sse_block_json(block: str) -> tuple[bool, object | None]:
    joined = "\n".join(
        ln[5:].lstrip() for ln in block.split("\n") if ln.startswith("data:")
    ).strip()
    if not joined:
        return False, None
    if joined == "[DONE]":
        return True, None
    try:
        return False, json.loads(joined)
    except json.JSONDecodeError, RecursionError:
        return False, None


def _apply_anthropic_1h_fallback(
    provider: ProviderName, c: UsageCounts, *, requested_1h_cache: bool
) -> tuple[UsageCounts, bool]:
    if provider == "anthropic" and requested_1h_cache and not c.bd and c.cw > 0:
        return replace(c, c1h=c.cw, unk=True), True
    return c, False


def _extract_json_body_usage(
    provider: ProviderName, raw_body: bytes, *, requested_1h_cache: bool
) -> tuple[UsageCounts | None, bool]:
    if not (text := raw_body.decode("utf-8", errors="ignore").strip()):
        return None, False
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError, RecursionError:
        return None, False
    if isinstance(parsed, dict):
        counts, ok = _extract_usage_from_obj(provider, parsed), parsed.get("error") is None
    elif isinstance(parsed, list):
        counts = None
        for item in parsed:
            counts = _merge_usage(counts, _extract_usage_from_obj(provider, item))
        ok = not any(isinstance(it, dict) and it.get("error") is not None for it in parsed)
    else:
        return None, False
    if counts is not None:
        counts, dg = _apply_anthropic_1h_fallback(
            provider, counts, requested_1h_cache=requested_1h_cache
        )
        ok = ok and not (counts.unk or dg)
    return counts, ok


_PEM_BEGIN_RE: Final[re.Pattern[str]] = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,32}PRIVATE KEY(?: BLOCK)?-----"
)
_PEM_END_RE: Final[re.Pattern[str]] = re.compile(
    r"-----END [A-Z0-9 ]{0,32}PRIVATE KEY(?: BLOCK)?-----"
)


class _SseFrameScrubber:
    """Stateful cross-frame SSE scrubber preserving PEM private-key redaction across events."""

    def __init__(self, base_scrubber: SecretScrubber, api_scrubber: SecretScrubber) -> None:
        self._base = base_scrubber
        self._api = api_scrubber
        self._in_pem = False

    def scrub_frame(self, frame_bytes: bytes) -> bytes:
        text = frame_bytes.decode("latin-1")
        sep = "\r\n\r\n" if text.endswith("\r\n\r\n") else "\n\n" if text.endswith("\n\n") else ""
        body = text[: len(text) - len(sep)]
        if self._in_pem:
            end_m = _PEM_END_RE.search(body)
            if end_m is None:
                return f": {REDACTED_TOKEN}{sep or '\n\n'}".encode("ascii")
            body = REDACTED_TOKEN + body[end_m.end() :]
            self._in_pem = False
        pos = 0
        while (begin_m := _PEM_BEGIN_RE.search(body, pos)) is not None:
            end_m = _PEM_END_RE.search(body, begin_m.end())
            if end_m is None:
                self._in_pem = True
                break
            pos = end_m.end()
        scrubbed = self._base.scrub_bytes(self._api.scrub_bytes(body.encode("latin-1")))
        return scrubbed + sep.encode("latin-1")


def _find_sse_separator(buf: bytearray, start: int = 0) -> tuple[int, int] | None:
    lf_i, crlf_i = buf.find(b"\n\n", start), buf.find(b"\r\n\r\n", start)
    if lf_i < 0 and crlf_i < 0:
        return None
    if crlf_i >= 0 and (lf_i < 0 or crlf_i < lf_i):
        return crlf_i, 4
    return lf_i, 2


def _utf8_len(val: object) -> int:
    return len(val.encode("utf-8")) if isinstance(val, str) else 0


def _extract_sse_delta_bytes(evt: object) -> int:
    """Count UTF-8 bytes of streamed assistant text payloads for conservative output metering."""
    if not isinstance(evt, dict):
        return 0
    total = 0
    for key in ("delta", "text", "content"):
        val = evt.get(key)
        total += _utf8_len(val)
        if isinstance(val, dict):
            total += sum(
                _utf8_len(val.get(k)) for k in ("text", "partial_json", "thinking", "content")
            )
    for ch in _dicts(evt.get("choices")):
        if isinstance(d := ch.get("delta"), dict):
            total += _utf8_len(d.get("content"))
    for cand in _dicts(evt.get("candidates")):
        if isinstance(ct := cand.get("content"), dict):
            total += sum(_utf8_len(p.get("text")) for p in _dicts(ct.get("parts")))
    return total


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
        return _merge_usage(self._running, UsageCounts(self._est_in, 0, 0, 0, est_out))

    def _compute_delta(
        self, counts: UsageCounts, *, basis: Literal["exact_proxy", "partial_proxy"]
    ) -> tuple[UsageCounts, ProxyUsage, ProxyUsage | None]:
        e, _ = _apply_anthropic_1h_fallback(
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
        self._reported = _merge_usage(self._reported, counts) or counts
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

    def emit_sync_abort(self, counts: UsageCounts) -> None:
        """Best-effort synchronous partial delta emit used during `CancelledError` unwind."""
        e, total, delta = self._compute_delta(counts, basis="partial_proxy")
        if delta is not None:
            if self._on_usage is not None:
                self._on_usage(self._binding.session_id, delta)
            self._commit_delta_sync(e, total, delta)

    def record_sse_block_sync(self, block: str) -> None:
        is_done, evt = _parse_sse_block_json(block)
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
            delta_b = _extract_sse_delta_bytes(evt)
            self._est_out_bytes += delta_b if delta_b else (len(block) // 16 if evt is None else 0)
        self._running = _merge_usage(
            self._running, _extract_usage_from_obj(self._binding.provider, evt)
        )

    async def flush_live_partial(self) -> None:
        eff_counts = self._effective_partial_counts()
        if eff_counts is not None:
            await self.emit(eff_counts, basis="partial_proxy", force=False)
            if not self._is_active():
                raise asyncio.CancelledError("Session revoked by live budget callback.")

    async def observe_sse_block(self, block: str) -> None:
        self.record_sse_block_sync(block)
        await self.flush_live_partial()

    async def finalize_sse(self) -> ProxyUsage | None:
        if self._running is None:
            est = self._effective_partial_counts()
            if est is None:
                return None
            self._mark_aborted()
            return await self.emit(est, basis="partial_proxy", force=True)
        counts, dg = _apply_anthropic_1h_fallback(
            self._binding.provider, self._running, requested_1h_cache=self._req_1h
        )
        ok = self._saw_terminal and not self._saw_error and not (counts.unk or dg)
        eff: Literal["exact_proxy", "partial_proxy"] = "exact_proxy" if ok else "partial_proxy"
        if eff == "partial_proxy":
            self._mark_aborted()
        out = await self.emit(counts, basis=eff, force=True)
        if out.cost_basis == "exact_proxy":
            self._finalized_exact = True
        return out

    async def finalize_json(self, raw_body: bytes) -> ProxyUsage | None:
        counts, ok = _extract_json_body_usage(
            self._binding.provider, raw_body, requested_1h_cache=self._req_1h
        )
        if counts is None:
            return None
        eff: Literal["exact_proxy", "partial_proxy"] = "exact_proxy" if ok else "partial_proxy"
        if eff == "partial_proxy":
            self._mark_aborted()
        out = await self.emit(counts, basis=eff, force=True)
        if out.cost_basis == "exact_proxy":
            self._finalized_exact = True
        return out

    async def _drain_inflight_emit(self) -> None:
        pending = self._inflight_emit
        if pending is None:
            return
        task, e, total, delta = pending
        self._inflight_emit = None
        try:
            await asyncio.shield(task)
        except SourdoughError, DatabaseError, ValueError, RuntimeError, OSError:
            return
        self._commit_delta_sync(e, total, delta)

    def _absorb_buffered_sse_sync(self, sse_buf: bytearray) -> None:
        if not sse_buf:
            return
        while (found := _find_sse_separator(sse_buf)) is not None:
            sep, adv = found
            block = bytes(sse_buf[:sep]).decode("utf-8", errors="ignore").replace("\r\n", "\n")
            del sse_buf[: sep + adv]
            self.record_sse_block_sync(block)
        if sse_buf:
            tail = bytes(sse_buf).decode("utf-8", errors="ignore").replace("\r\n", "\n")
            sse_buf.clear()
            self.record_sse_block_sync(tail)

    async def finalize_partial_on_abort(self, raw_chunks: list[bytes], sse_buf: bytearray) -> None:
        if self._finalized_exact:
            return
        await self._drain_inflight_emit()
        self._mark_aborted()
        with contextlib.suppress(SourdoughError, DatabaseError, ValueError, RuntimeError, OSError):
            self._absorb_buffered_sse_sync(sse_buf)
            counts = self._running
            if counts is None and raw_chunks:
                counts, _ = _extract_json_body_usage(
                    self._binding.provider, b"".join(raw_chunks), requested_1h_cache=self._req_1h
                )
            if counts is not None:
                self._running = _merge_usage(self._running, counts)
            final_counts = self._effective_partial_counts()
            if final_counts is not None:
                self.emit_sync_abort(final_counts)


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
            self._stale_close_tasks.add(task)
            task.add_done_callback(self._stale_close_tasks.discard)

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
        with self._lock:
            client, self._client = self._client, None
            self._client_loop = None
        if client is not None and not client.is_closed:
            await client.aclose()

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
        if not _MODEL_NAME_RE.fullmatch(pinned_model):
            raise ValidationError("invalid_model", f"Invalid model identifier: {pinned_model!r}")
        if pinned_model not in self._rate_cards:
            raise PolicyDeniedError("unpriced_model", f"Model {pinned_model!r} is unpriced.")
        if provider not in _PROVIDER_DEFAULT_BASE_URLS:
            raise ValidationError("invalid_provider", f"Unsupported provider: {provider!r}")
        base_url = _validate_base_url(upstream_base_url or _PROVIDER_DEFAULT_BASE_URLS[provider])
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

    def _reject_openai_cache_ttl(self, raw_ttl: object, *, label: str) -> None:
        if raw_ttl not in {None, "in_memory", "in-memory"}:
            raise PolicyDeniedError(
                "unsupported_cache_retention", f"Unsupported OpenAI {label}={raw_ttl!r}."
            )

    def _inspect_openai_cache_controls(self, payload: dict[str, object]) -> None:
        self._reject_openai_cache_ttl(
            payload.get("prompt_cache_retention"), label="prompt_cache_retention"
        )
        if (pco := payload.get("prompt_cache_options")) is not None:
            if not isinstance(pco, dict):
                raise ValidationError("invalid_cache_control", "prompt_cache_options must be dict.")
            self._reject_openai_cache_ttl(pco.get("ttl"), label="prompt_cache_options.ttl")
            self._reject_openai_cache_ttl(
                pco.get("retention"), label="prompt_cache_options.retention"
            )
        items = (
            payload.get("input")
            if isinstance(payload.get("input"), list)
            else payload.get("messages")
        )
        for it in _dicts(items):
            for blk in _dicts(it.get("content")):
                if (bp := blk.get("prompt_cache_breakpoint")) is not None:
                    if not isinstance(bp, dict):
                        raise ValidationError(
                            "invalid_cache_control", "prompt_cache_breakpoint must be dict."
                        )
                    self._reject_openai_cache_ttl(bp.get("ttl"), label="prompt_cache_breakpoint")
                    self._reject_openai_cache_ttl(
                        bp.get("retention"), label="prompt_cache_breakpoint"
                    )

    def _enforce_openai_body_policy(self, clean_path: str, payload: dict[str, object]) -> None:
        if (tier := payload.get("service_tier")) not in {None, "default", "auto"}:
            raise PolicyDeniedError("unpriced_service_tier", f"Unpriced service_tier={tier!r}.")
        self._inspect_openai_cache_controls(payload)
        payload["store"] = False
        if clean_path == "/v1/responses":
            if payload.get("background") is True:
                raise PolicyDeniedError(
                    "background_mode_denied", "background=true denied under ZDR."
                )
        elif payload.get("stream") is True:
            raw_opts = payload.get("stream_options")
            opts = dict(raw_opts) if isinstance(raw_opts, dict) else {}
            opts["include_usage"] = True
            payload["stream_options"] = opts

    def _reject_tool_entry(self, provider: ProviderName, tool: object) -> None:
        if not isinstance(tool, dict):
            return
        if provider == "google":
            if any(k not in {"functionDeclarations", "function_declarations"} for k in tool):
                raise PolicyDeniedError("provider_hosted_tool_denied", "Google hosted tool denied.")
        elif (tt := tool.get("type")) not in {None, "function", "custom"}:
            raise PolicyDeniedError("provider_hosted_tool_denied", f"Hosted tool {tt!r} denied.")

    def _reject_hosted_provider_tools(
        self, provider: ProviderName, payload: dict[str, object]
    ) -> None:
        for key in _DENIED_HOSTED_PAYLOAD_KEYS:
            if payload.get(key) is not None:
                raise PolicyDeniedError("provider_hosted_tool_denied", f"Field {key!r} is denied.")
        if provider == "anthropic":
            for fld, ok_vals, code in (
                ("speed", {None, "standard"}, "unpriced_speed_mode"),
                ("inference_geo", {None, "global"}, "unpriced_inference_geo"),
                ("service_tier", {None, "standard", "auto"}, "unpriced_service_tier"),
            ):
                if payload.get(fld) not in ok_vals:
                    raise PolicyDeniedError(code, f"Anthropic {fld}={payload.get(fld)!r} unpriced.")
        for tool in _dicts(payload.get("tools")):
            self._reject_tool_entry(provider, tool)

    def _check_cc(self, cc: object) -> bool:
        if cc is None:
            return False
        if not isinstance(cc, dict):
            raise ValidationError("invalid_cache_control", "cache_control must be an object.")
        if cc.get("type") not in {None, "ephemeral"}:
            raise PolicyDeniedError("unsupported_cache_type", f"Bad type={cc.get('type')!r}.")
        if (ttl := cc.get("ttl")) not in {None, "5m", "1h"}:
            raise PolicyDeniedError("unsupported_cache_ttl", f"Unsupported ttl={ttl!r}.")
        return ttl == "1h"

    def _check_block_cc(self, blocks: object, *, nested: bool) -> bool:
        has_1h = False
        for blk in _dicts(blocks):
            if "cache_control" in blk:
                has_1h = self._check_cc(blk["cache_control"]) or has_1h
            if nested and blk.get("type") == "tool_result":
                has_1h = self._check_block_cc(blk.get("content"), nested=False) or has_1h
        return has_1h

    def _inspect_anthropic_cache_controls(self, payload: dict[str, object]) -> bool:
        has_1h = self._check_cc(payload.get("cache_control"))
        for k in ("system", "tools"):
            has_1h = self._check_block_cc(payload.get(k), nested=False) or has_1h
        for msg in _dicts(payload.get("messages")):
            has_1h = self._check_block_cc(msg.get("content"), nested=True) or has_1h
        return has_1h

    def _prepare_json_body(
        self, binding: ProxySessionBinding, clean_path: str, raw_body: bytes
    ) -> tuple[bytes, bool]:
        if len(raw_body) > _MAX_REQUEST_BYTES:
            raise PayloadTooLargeError("request_too_large", "LLM proxy request exceeds 10 MiB.")
        try:
            payload = json.loads(raw_body.decode("utf-8"), parse_constant=_reject_non_finite)
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
            raise ValidationError("invalid_json", "LLM proxy requires valid finite JSON.") from exc
        if not isinstance(payload, dict):
            raise ValidationError("invalid_json", "LLM proxy request JSON must be an object.")
        self._reject_hosted_provider_tools(binding.provider, payload)
        _reject_remote_content_urls(binding.provider, payload)
        req_1h = False
        if binding.provider in {"openai", "anthropic"}:
            if (rm := payload.get("model")) is not None and rm != binding.pinned_model:
                raise PolicyDeniedError(
                    "model_pin_violation", f"Model {rm!r} violates {binding.pinned_model!r}."
                )
            payload["model"] = binding.pinned_model
        if binding.provider == "anthropic":
            req_1h = self._inspect_anthropic_cache_controls(payload)
        elif binding.provider == "openai":
            self._enforce_openai_body_policy(clean_path, payload)
        return json.dumps(payload, separators=(",", ":"), allow_nan=False).encode(), req_1h

    def _build_upstream_headers(
        self, binding: ProxySessionBinding, api_key: str, caller_headers: Mapping[str, str]
    ) -> dict[str, str]:
        if len(caller_headers) > _MAX_CALLER_HEADERS:
            raise ValidationError("too_many_headers", "Excessive caller headers rejected.")
        allowed = (
            _ANTHROPIC_ALLOW_HEADERS if binding.provider == "anthropic" else _COMMON_ALLOW_HEADERS
        )
        out: dict[str, str] = {"content-type": "application/json", "accept-encoding": "identity"}
        for k, v in caller_headers.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise ValidationError("invalid_header", "Headers must be strings.")
            lk = k.strip().lower()
            if lk not in allowed:
                continue
            if len(v) > _MAX_HEADER_VAL_LEN or any(ord(c) < 32 or ord(c) >= 127 for c in v):
                raise ValidationError("invalid_header", f"Invalid header value for {lk!r}.")
            if lk == "anthropic-beta":
                betas = [t.strip() for t in v.split(",") if t.strip() in _ALLOWED_ANTHROPIC_BETAS]
                if betas:
                    out[lk] = ",".join(betas)
                continue
            out[lk] = v.strip()
        if binding.provider == "openai":
            out["authorization"] = f"Bearer {api_key}"
        elif binding.provider == "anthropic":
            out["x-api-key"] = api_key
            out.setdefault("anthropic-version", "2023-06-01")
        else:
            out["x-goog-api-key"] = api_key
        return out

    def _is_token_active(self, session_id: str, tok_hash: str) -> bool:
        with self._lock:
            cur = self._by_session.get(session_id)
            return cur is not None and cur[0] == tok_hash

    def _scrub_with(self, raw: bytes, api_scrubber: SecretScrubber) -> bytes:
        return self._scrubber.scrub_bytes(api_scrubber.scrub_bytes(raw))

    def _register_inflight_or_fail(
        self, tok_hash: str, binding: ProxySessionBinding, task: asyncio.Task[object] | None
    ) -> None:
        with self._lock:
            cur = self._by_session.get(binding.session_id)
            if cur is None or cur[0] != tok_hash or cur[1] is not binding:
                raise AuthError("proxy_token_revoked", "LLM proxy token was revoked.")
            if task is not None:
                self._inflight.setdefault(binding.session_id, set()).add(task)

    def _handoff_inflight_or_fail(
        self,
        tok_hash: str,
        binding: ProxySessionBinding,
        old_task: asyncio.Task[object] | None,
        new_task: asyncio.Task[object] | None,
    ) -> None:
        with self._lock:
            if (
                old_task is not None
                and old_task is not new_task
                and (grp := self._inflight.get(binding.session_id)) is not None
            ):
                grp.discard(old_task)
                if not grp:
                    self._inflight.pop(binding.session_id, None)
            cur = self._by_session.get(binding.session_id)
            if cur is None or cur[0] != tok_hash or cur[1] is not binding:
                raise AuthError("proxy_token_revoked", "LLM proxy token was revoked.")
            if new_task is not None:
                self._inflight.setdefault(binding.session_id, set()).add(new_task)

    def _unregister_inflight(self, session_id: str, task: asyncio.Task[object] | None) -> None:
        if task is None:
            return
        with self._lock:
            if (grp := self._inflight.get(session_id)) is not None:
                grp.discard(task)
                if not grp:
                    self._inflight.pop(session_id, None)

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
        *,
        meter: _StreamMeter,
        api_scrubber: SecretScrubber,
        sse_buf: bytearray,
        stream_ref: ProxyStream,
    ) -> AsyncIterator[bytes]:
        frame_scrubber = _SseFrameScrubber(self._scrubber, api_scrubber)
        async for data in self._iter_decompressed_bounded(resp, decomp):
            scan_start = max(0, len(sse_buf) - 3)
            sse_buf.extend(data)
            ready: list[tuple[str, bytes]] = []
            while (found := _find_sse_separator(sse_buf, scan_start)) is not None:
                sep, adv = found
                frame_bytes = bytes(sse_buf[: sep + adv])
                block_text = (
                    bytes(sse_buf[:sep]).decode("utf-8", errors="ignore").replace("\r\n", "\n")
                )
                del sse_buf[: sep + adv]
                scan_start = 0
                ready.append((block_text, frame_bytes))
            for block_text, _ in ready:
                meter.record_sse_block_sync(block_text)
            if ready:
                await meter.flush_live_partial()
            for _, frame_bytes in ready:
                yield frame_scrubber.scrub_frame(frame_bytes)
        if sse_buf:
            tail = bytes(sse_buf)
            sse_buf.clear()
            meter.record_sse_block_sync(tail.decode("utf-8", errors="ignore").replace("\r\n", "\n"))
            await meter.flush_live_partial()
            yield frame_scrubber.scrub_frame(tail)
        stream_ref.final_usage = await meter.finalize_sse()

    async def _stream_json_response(
        self,
        resp: httpx.Response,
        decomp: zlib._Decompress | None,
        *,
        meter: _StreamMeter,
        api_scrubber: SecretScrubber,
        raw_chunks: list[bytes],
        stream_ref: ProxyStream,
    ) -> AsyncIterator[bytes]:
        async for data in self._iter_decompressed_bounded(resp, decomp):
            raw_chunks += (data,)
        body = b"".join(raw_chunks)
        stream_ref.final_usage = await meter.finalize_json(body)
        if body:
            yield self._scrub_with(body, api_scrubber)

    def _require_token_active(self, session_id: str, tok_hash: str) -> None:
        if not self._is_token_active(session_id, tok_hash):
            raise AuthError("proxy_token_revoked", "LLM proxy token was revoked.")

    async def _send_upstream_stream(
        self,
        *,
        tok_hash: str,
        binding: ProxySessionBinding,
        url: str,
        rewritten: bytes,
        headers: dict[str, str],
        api_scrubber: SecretScrubber,
        open_task: asyncio.Task[object] | None,
    ) -> tuple[httpx.Response, zlib._Decompress | None]:
        self._register_inflight_or_fail(tok_hash, binding, open_task)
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
            safe_msg = api_scrubber.scrub_text(self._scrubber.scrub_text(str(exc)))
            raise BadGatewayError(
                "llm_upstream_error", f"LLM upstream failed: {safe_msg}"
            ) from None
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
    ) -> ProxyStream:
        """Validate request, connect upstream, and return a live scrubbed `ProxyStream`."""
        tok_hash, binding = self._authenticate(bearer_token)
        if binding.provider != provider:
            raise ForbiddenError("provider_pin_violation", "Token bound to a different provider.")
        clean_path, clean_query = validate_inference_path(provider, raw_path, binding.pinned_model)
        rewritten, req_1h = self._prepare_json_body(binding, clean_path, raw_body)
        api_key = self._secret_store.get(binding.secret_store_ref)
        api_scrubber = SecretScrubber((api_key,))
        headers = self._build_upstream_headers(binding, api_key, caller_headers)
        url = f"{binding.upstream_base_url}{clean_path}" + (
            f"?{clean_query}" if clean_query else ""
        )
        deadline = time.monotonic() + self._timeout
        open_task = asyncio.current_task()
        resp, decomp = await self._send_upstream_stream(
            tok_hash=tok_hash,
            binding=binding,
            url=url,
            rewritten=rewritten,
            headers=headers,
            api_scrubber=api_scrubber,
            open_task=open_task,
        )
        ct = resp.headers.get("content-type", "application/json")
        is_sse = ct.lower().startswith("text/event-stream")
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
        raw_chunks: list[bytes] = []
        sse_buf = bytearray()
        stream_ref: ProxyStream

        async def _close_stream() -> None:
            try:
                await resp.aclose()
            finally:
                self._unregister_inflight(binding.session_id, open_task)

        async def _iter_chunks() -> AsyncGenerator[bytes]:
            stream_task = asyncio.current_task()
            metered = False
            try:
                self._handoff_inflight_or_fail(tok_hash, binding, open_task, stream_task)
                rem = max(0.001, deadline - time.monotonic())
                async with asyncio.timeout(rem):
                    gen = (
                        self._stream_sse_response(
                            resp,
                            decomp,
                            meter=meter,
                            api_scrubber=api_scrubber,
                            sse_buf=sse_buf,
                            stream_ref=stream_ref,
                        )
                        if is_sse
                        else self._stream_json_response(
                            resp,
                            decomp,
                            meter=meter,
                            api_scrubber=api_scrubber,
                            raw_chunks=raw_chunks,
                            stream_ref=stream_ref,
                        )
                    )
                    async for out_chunk in gen:
                        yield out_chunk
                    metered = True
            except AuthError as exc:
                raise asyncio.CancelledError("Proxy token revoked before stream read.") from exc
            except (httpx.TimeoutException, TimeoutError) as exc:
                raise GatewayTimeoutError(
                    "llm_upstream_timeout", "LLM upstream stream timed out."
                ) from exc
            except (httpx.HTTPError, httpx.StreamError) as exc:
                safe_msg = api_scrubber.scrub_text(self._scrubber.scrub_text(str(exc)))
                raise BadGatewayError(
                    "llm_upstream_error", f"LLM upstream stream failed: {safe_msg}"
                ) from None
            finally:
                try:
                    if not metered:
                        await meter.finalize_partial_on_abort(raw_chunks, sse_buf)
                finally:
                    try:
                        await stream_ref.aclose()
                    finally:
                        self._unregister_inflight(binding.session_id, stream_task)

        stream_ref = ProxyStream(
            status_code=resp.status_code,
            content_type=ct,
            _iter_fn=_iter_chunks,
            _close_fn=_close_stream,
            _is_active_fn=lambda: self._is_token_active(binding.session_id, tok_hash),
        )
        return stream_ref

    async def forward_inference(
        self,
        *,
        bearer_token: str,
        provider: ProviderName,
        raw_path: str,
        raw_body: bytes,
        caller_headers: Mapping[str, str],
    ) -> ProxyResult:
        """Buffer one complete `open_inference_stream` response for callers needing full bytes."""
        stream = await self.open_inference_stream(
            bearer_token=bearer_token,
            provider=provider,
            raw_path=raw_path,
            raw_body=raw_body,
            caller_headers=caller_headers,
        )
        try:
            chunks = [chunk async for chunk in stream.iter_chunks()]
        finally:
            await stream.aclose()
        return ProxyResult(
            stream.status_code, stream.content_type, b"".join(chunks), stream.final_usage
        )
