"""Host-side BYOK/ZDR LlmBudgetProxy with inference allowlist, model pinning, and 0ms pause kill."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import re
import secrets
import threading
import urllib.parse
import zlib
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final, Literal

import httpx

from sourdough.boundary.secrets import SecretScrubber
from sourdough.kernel.errors import AuthError, ForbiddenError, PolicyDeniedError, ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from sourdough.kernel.ports import SecretStore

ProviderName = Literal["openai", "anthropic", "google"]


@dataclass(frozen=True, slots=True)
class ModelRate:
    """Exact integer USD micro-units per 1,000,000 tokens (+ optional long-context tier)."""

    input_micros_per_1m: int
    cached_input_micros_per_1m: int
    cache_creation_input_micros_per_1m: int
    output_micros_per_1m: int
    cache_creation_1h_input_micros_per_1m: int | None = None
    long_context: tuple[int, int, int, int] | None = None


_LC200: Final[tuple[int, int, int, int]] = (200_000, 20, 15, 20)
_LC272: Final[tuple[int, int, int, int]] = (272_000, 20, 15, 20)

DEFAULT_MODEL_RATES: Final[Mapping[str, ModelRate]] = {
    "gpt-6-luna": ModelRate(250_000, 125_000, 312_500, 2_000_000, 625_000),
    "gpt-6.2-sol": ModelRate(2_500_000, 1_250_000, 3_125_000, 15_000_000, 6_250_000),
    "gpt-5.6-luna": ModelRate(250_000, 125_000, 312_500, 2_000_000, 625_000),
    "gpt-5.6-terra": ModelRate(1_250_000, 625_000, 1_562_500, 10_000_000, 3_125_000),
    "gpt-5.6-sol": ModelRate(2_500_000, 1_250_000, 3_125_000, 15_000_000, 6_250_000),
    "gpt-5.4": ModelRate(2_500_000, 250_000, 2_500_000, 15_000_000, None, _LC272),
    "gpt-5.3-codex": ModelRate(1_750_000, 175_000, 1_750_000, 14_000_000),
    "gpt-4o-mini": ModelRate(150_000, 75_000, 150_000, 600_000),
    "claude-sonnet-4": ModelRate(3_000_000, 300_000, 3_750_000, 15_000_000, 6_000_000, _LC200),
    "claude-sonnet-4-5": ModelRate(3_000_000, 300_000, 3_750_000, 15_000_000, 6_000_000, _LC200),
    "claude-sonnet-4-6": ModelRate(3_000_000, 300_000, 3_750_000, 15_000_000, 6_000_000),
    "claude-opus-4-6": ModelRate(5_000_000, 500_000, 6_250_000, 25_000_000, 10_000_000),
    "gemini-2.5-flash": ModelRate(300_000, 30_000, 300_000, 2_500_000),
    "gemini-2.5-pro": ModelRate(1_250_000, 125_000, 1_250_000, 10_000_000, None, _LC200),
    "test-model": ModelRate(100_000, 50_000, 100_000, 200_000),
}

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
_MODEL_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}\Z")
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
_OPENAI_CW_DEFAULT_KEYS: Final[frozenset[str]] = frozenset(
    (
        "30m",
        "default",
        "in_memory",
        "in-memory",
        "ephemeral_30m",
        "ttl_30m_tokens",
        "cache_write_30m_tokens",
        "cache_write_default_tokens",
    )
)
_OPENAI_CW_EXT_KEYS: Final[frozenset[str]] = frozenset(
    (
        "12h",
        "extended",
        "ephemeral_12h",
        "ttl_12h_tokens",
        "cache_write_12h_tokens",
        "cache_write_extended_tokens",
    )
)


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
class _UsageCounts:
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


def _extract_anthropic_usage(usage: dict[str, object]) -> _UsageCounts | None:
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
    return _UsageCounts(
        t_in, c_read or 0, c_write_total, c_write_1h, u_out or 0, saw_breakdown, saw_unknown
    )


def _classify_openai_cw_entry(k: str, v: object) -> tuple[int, int, bool]:
    cnt = _nonneg_int(v)
    if k in _OPENAI_CW_DEFAULT_KEYS:
        return cnt or 0, 0, False
    if k in _OPENAI_CW_EXT_KEYS:
        return 0, cnt or 0, False
    return 0, cnt or 0, (cnt is None or cnt > 0)


def _extract_openai_cache_writes(details: dict[str, object]) -> tuple[int, int, bool, bool]:
    c_total = _nonneg_int(details.get("cache_write_tokens")) or 0
    c_def = c_ext = 0
    saw_unk = saw_bd = False
    entries: list[tuple[str, object]] = []
    for k, v in details.items():
        if k in {"cache_write_tokens", "cache_write_tokens_details"} and isinstance(v, dict):
            saw_bd = True
            entries.extend(v.items())
        elif k != "cache_write_tokens" and k.startswith("cache_write_"):
            saw_bd = True
            entries.append((k, v))
    for k, v in entries:
        d, e, unk = _classify_openai_cw_entry(k, v)
        c_def, c_ext, saw_unk = c_def + d, c_ext + e, saw_unk or unk
    c_total = max(c_total, c_def + c_ext)
    if saw_bd and c_total > c_def + c_ext:
        c_ext += c_total - c_def - c_ext
        saw_unk = True
    return c_total, c_ext, saw_bd, saw_unk


def _extract_openai_usage(usage: dict[str, object]) -> _UsageCounts | None:
    inp = _nonneg_int(usage.get("input_tokens" if "input_tokens" in usage else "prompt_tokens"))
    out = _nonneg_int(
        usage.get("output_tokens" if "output_tokens" in usage else "completion_tokens")
    )
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
    cached = _nonneg_int(details.get("cached_tokens")) if isinstance(details, dict) else None
    c_write, c_ext, saw_bd, saw_unk = (
        _extract_openai_cache_writes(details) if isinstance(details, dict) else (0, 0, False, False)
    )
    if inp is None and cached is None and out is None and c_write == 0:
        return None
    t_in = max(inp or 0, (cached or 0) + c_write)
    c_rd = min(cached or 0, t_in)
    return _UsageCounts(
        t_in, c_rd, min(c_write, t_in - c_rd), min(c_ext, c_write), out or 0, saw_bd, saw_unk
    )


def _extract_usage_from_obj(provider: ProviderName, payload: object) -> _UsageCounts | None:
    if not isinstance(payload, dict):
        return None
    if provider == "google":
        meta = payload.get("usageMetadata")
        if not isinstance(meta, dict):
            return None
        inp = _nonneg_int(meta.get("promptTokenCount"))
        cached = _nonneg_int(meta.get("cachedContentTokenCount"))
        out = _nonneg_int(meta.get("candidatesTokenCount"))
        thoughts = _nonneg_int(meta.get("thoughtsTokenCount"))
        if inp is None and cached is None and out is None and thoughts is None:
            return None
        t_in = inp or 0
        return _UsageCounts(t_in, min(cached or 0, t_in), 0, 0, (out or 0) + (thoughts or 0))
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        nested = payload.get("response") or payload.get("message")
        usage = nested.get("usage") if isinstance(nested, dict) else None
    if not isinstance(usage, dict):
        return None
    return (
        _extract_anthropic_usage(usage) if provider == "anthropic" else _extract_openai_usage(usage)
    )


def _merge_usage(a: _UsageCounts | None, b: _UsageCounts | None) -> _UsageCounts | None:
    if a is None or b is None:
        return a or b
    return _UsageCounts(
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


def _extract_sse_usage(provider: ProviderName, text: str) -> tuple[_UsageCounts | None, bool]:
    merged: _UsageCounts | None = None
    saw_terminal = saw_error = False
    for block in text.replace("\r\n", "\n").split("\n\n"):
        is_done, evt = _parse_sse_block_json(block)
        if is_done:
            saw_terminal = True
            continue
        if isinstance(evt, dict):
            et = evt.get("type")
            saw_error = (
                saw_error
                or et in {"error", "response.failed", "response.incomplete"}
                or bool(evt.get("error"))
            )
            saw_terminal = (
                saw_terminal
                or et in {"message_delta", "message_stop", "response.completed"}
                or (provider == "google" and isinstance(evt.get("usageMetadata"), dict))
            )
        merged = _merge_usage(merged, _extract_usage_from_obj(provider, evt))
    return merged, (saw_terminal and not saw_error)


def _apply_anthropic_1h_fallback(
    provider: ProviderName, c: _UsageCounts, *, requested_1h_cache: bool
) -> tuple[_UsageCounts, bool]:
    if provider in {"anthropic", "openai"} and requested_1h_cache and not c.bd and c.cw > 0:
        return replace(c, c1h=c.cw, unk=True), True
    return c, False


def _extract_usage_from_body(
    provider: ProviderName, raw_body: bytes, *, requested_1h_cache: bool = False
) -> tuple[_UsageCounts | None, bool]:
    """Return `(usage_counts, is_complete)` where incomplete/in-stream-error SSE yields False."""
    if not (text := raw_body.decode("utf-8", errors="ignore").strip()):
        return None, False
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError, RecursionError:
        parsed = None
    if isinstance(parsed, dict):
        counts, ok = _extract_usage_from_obj(provider, parsed), parsed.get("error") is None
    elif isinstance(parsed, list):
        counts = None
        for item in parsed:
            counts = _merge_usage(counts, _extract_usage_from_obj(provider, item))
        ok = not any(isinstance(it, dict) and it.get("error") is not None for it in parsed)
    else:
        counts, ok = _extract_sse_usage(provider, text)
    if counts is not None:
        counts, dg = _apply_anthropic_1h_fallback(
            provider, counts, requested_1h_cache=requested_1h_cache
        )
        ok = ok and not (counts.unk or dg)
    return counts, ok


class _StreamMeter:
    """Tracks monotonic cumulative SSE usage and emits non-overlapping live deltas."""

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
    ) -> None:
        self._rate_cards, self._on_usage, self._is_active = rate_cards, on_usage, is_active
        self._is_aborted, self._mark_aborted = is_aborted, mark_aborted
        self._binding, self._req_1h = binding, req_1h
        self._sse_buf = bytearray()
        self._running: _UsageCounts | None = None
        self._reported = _UsageCounts(0, 0, 0, 0, 0)
        self._reported_cost = 0
        self._emitted_partial = False

    def emit(
        self, counts: _UsageCounts, *, basis: Literal["exact_proxy", "partial_proxy"]
    ) -> ProxyUsage:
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
        if di or dc or dw or do or dm or upgrade:
            self._reported = _merge_usage(r, e) or e
            self._reported_cost = max(self._reported_cost, cost)
            self._emitted_partial = eff == "partial_proxy"
            if self._on_usage is not None:
                self._on_usage(self._binding.session_id, ProxyUsage(di, dc, dw, do, dm, eff, d1))
        return ProxyUsage(e.inp, e.crd, e.cw, e.out, cost, eff, e.c1h)

    def feed_sse(self, data: bytes) -> None:
        if not data:
            return
        self._sse_buf.extend(data)
        while True:
            lf_i, crlf_i = self._sse_buf.find(b"\n\n"), self._sse_buf.find(b"\r\n\r\n")
            if lf_i < 0 and crlf_i < 0:
                break
            sep, adv = (crlf_i, 4) if (crlf_i >= 0 and (lf_i < 0 or crlf_i < lf_i)) else (lf_i, 2)
            block = (
                bytes(self._sse_buf[:sep]).decode("utf-8", errors="ignore").replace("\r\n", "\n")
            )
            del self._sse_buf[: sep + adv]
            _, evt = _parse_sse_block_json(block)
            self._running = _merge_usage(
                self._running, _extract_usage_from_obj(self._binding.provider, evt)
            )
            if self._running is not None:
                self.emit(self._running, basis="partial_proxy")
                if not self._is_active():
                    raise asyncio.CancelledError("Session revoked by live budget callback.")

    def finalize(
        self, body: bytes, *, basis: Literal["exact_proxy", "partial_proxy"]
    ) -> ProxyUsage | None:
        counts, ok = _extract_usage_from_body(
            self._binding.provider, body, requested_1h_cache=self._req_1h
        )
        if counts is None:
            return None
        eff: Literal["exact_proxy", "partial_proxy"] = (
            "exact_proxy" if (basis == "exact_proxy" and ok) else "partial_proxy"
        )
        if eff == "partial_proxy":
            self._mark_aborted()
        return self.emit(counts, basis=eff)

    def finalize_partial_safe(self, chunks: list[bytes]) -> None:
        self._mark_aborted()
        with contextlib.suppress(PolicyDeniedError, ValidationError, ValueError, RuntimeError):
            self.finalize(b"".join(chunks), basis="partial_proxy")


class LlmBudgetProxy:
    """Host-side BYOK inference proxy enforcing model pinning, exact micros, and 0ms pause kill."""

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

    def _check_openai_cache_ttl(self, raw_ttl: object) -> bool:
        if raw_ttl is None or raw_ttl in {"in_memory", "in-memory", "30m", "default"}:
            return False
        if raw_ttl == "12h":
            return True
        raise PolicyDeniedError(
            "unsupported_cache_retention", f"Unsupported cache TTL: {raw_ttl!r}"
        )

    def _inspect_openai_cache_controls(self, payload: dict[str, object]) -> bool:
        has_ext = self._check_openai_cache_ttl(payload.get("prompt_cache_retention"))
        if isinstance(pco := payload.get("prompt_cache_options"), dict):
            has_ext = self._check_openai_cache_ttl(pco.get("ttl")) or has_ext
        items = (
            payload.get("input")
            if isinstance(payload.get("input"), list)
            else payload.get("messages")
        )
        for it in _dicts(items):
            for blk in _dicts(it.get("content")):
                if isinstance(bp := blk.get("prompt_cache_breakpoint"), dict):
                    has_ext = self._check_openai_cache_ttl(bp.get("ttl")) or has_ext
        return has_ext

    def _enforce_openai_body_policy(self, clean_path: str, payload: dict[str, object]) -> bool:
        if (tier := payload.get("service_tier")) not in {None, "default", "auto"}:
            raise PolicyDeniedError("unpriced_service_tier", f"Unpriced service_tier={tier!r}.")
        has_ext = self._inspect_openai_cache_controls(payload)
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
        return has_ext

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
            raise ValidationError("request_too_large", "LLM proxy request exceeds 10 MiB.")
        try:
            payload = json.loads(raw_body.decode("utf-8"), parse_constant=_reject_non_finite)
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
            raise ValidationError("invalid_json", "LLM proxy requires valid finite JSON.") from exc
        if not isinstance(payload, dict):
            raise ValidationError("invalid_json", "LLM proxy request JSON must be an object.")
        self._reject_hosted_provider_tools(binding.provider, payload)
        _reject_remote_content_urls(binding.provider, payload)
        req_ext = False
        if binding.provider in {"openai", "anthropic"}:
            if (rm := payload.get("model")) is not None and rm != binding.pinned_model:
                raise PolicyDeniedError(
                    "model_pin_violation", f"Model {rm!r} violates {binding.pinned_model!r}."
                )
            payload["model"] = binding.pinned_model
        if binding.provider == "anthropic":
            req_ext = self._inspect_anthropic_cache_controls(payload)
        elif binding.provider == "openai":
            req_ext = self._enforce_openai_body_policy(clean_path, payload)
        return json.dumps(payload, separators=(",", ":"), allow_nan=False).encode(), req_ext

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

    def _scrub_response_bytes(self, raw: bytes, api_key: str) -> bytes:
        return self._scrubber.scrub_bytes(SecretScrubber((api_key,)).scrub_bytes(raw))

    def _register_inflight_or_fail(
        self, tok_hash: str, binding: ProxySessionBinding, task: asyncio.Task[object] | None
    ) -> None:
        with self._lock:
            cur = self._by_session.get(binding.session_id)
            if cur is None or cur[0] != tok_hash or cur[1] is not binding:
                raise AuthError("proxy_token_revoked", "LLM proxy token was revoked.")
            if task is not None:
                self._inflight.setdefault(binding.session_id, set()).add(task)

    def _make_decompressor(self, resp: httpx.Response) -> zlib._Decompress | None:
        enc = resp.headers.get("content-encoding", "").strip().lower()
        if enc in {"", "identity"}:
            return None
        if enc in {"gzip", "deflate"}:
            return zlib.decompressobj(16 + zlib.MAX_WBITS if enc == "gzip" else zlib.MAX_WBITS)
        raise PolicyDeniedError("upstream_unsupported_encoding", f"Unsupported encoding: {enc!r}")

    def _append_and_meter(
        self, decoded: list[bytes], data: bytes, total: int, sse_meter: _StreamMeter | None
    ) -> int:
        if len(data) > (rem := _MAX_RESPONSE_BYTES - total):
            decoded.append(data[:rem])
            raise ValidationError("proxy_response_too_large", "Response exceeded 16 MiB.")
        if data:
            decoded.append(data)
            if sse_meter is not None:
                sse_meter.feed_sse(data)
        return total + len(data)

    async def _stream_bounded_body(
        self, resp: httpx.Response, decoded: list[bytes], meter: _StreamMeter
    ) -> bytes:
        decomp = self._make_decompressor(resp)
        ct = resp.headers.get("content-type", "").lower()
        sse_meter = meter if ct.startswith("text/event-stream") else None
        total = 0
        async for chunk in resp.aiter_raw():
            if decomp is None:
                total = self._append_and_meter(decoded, chunk, total, sse_meter)
                continue
            try:
                part = decomp.decompress(chunk, _MAX_RESPONSE_BYTES - total + 1)
            except zlib.error as exc:
                raise ValidationError("corrupt_upstream_gzip", "Invalid compressed body.") from exc
            total = self._append_and_meter(decoded, part, total, sse_meter)
            if decomp.unconsumed_tail:
                raise ValidationError("proxy_response_too_large", "Decompressed body > 16 MiB.")
        if decomp is not None:
            try:
                flushed = decomp.flush(_MAX_RESPONSE_BYTES - total + 1)
            except zlib.error as exc:
                raise ValidationError("corrupt_upstream_gzip", "Invalid compressed body.") from exc
            self._append_and_meter(decoded, flushed, total, sse_meter)
        return b"".join(decoded)

    async def forward_inference(
        self,
        *,
        bearer_token: str,
        provider: ProviderName,
        raw_path: str,
        raw_body: bytes,
        caller_headers: Mapping[str, str],
    ) -> ProxyResult:
        """Validate token/path/model, inject BYOK key, stream, scrub, and meter exact micros."""
        tok_hash, binding = self._authenticate(bearer_token)
        if binding.provider != provider:
            raise ForbiddenError("provider_pin_violation", "Token bound to a different provider.")
        clean_path, clean_query = validate_inference_path(provider, raw_path, binding.pinned_model)
        rewritten, req_1h = self._prepare_json_body(binding, clean_path, raw_body)
        api_key = self._secret_store.get(binding.secret_store_ref)
        headers = self._build_upstream_headers(binding, api_key, caller_headers)
        url = f"{binding.upstream_base_url}{clean_path}" + (
            f"?{clean_query}" if clean_query else ""
        )
        current_task = asyncio.current_task()
        self._register_inflight_or_fail(tok_hash, binding, current_task)
        decoded_chunks: list[bytes] = []
        meter = _StreamMeter(
            rate_cards=self._rate_cards,
            on_usage=self._on_usage,
            is_active=lambda: self._is_token_active(binding.session_id, tok_hash),
            is_aborted=lambda: self._is_session_aborted(binding.session_id),
            mark_aborted=lambda: self._mark_session_aborted(binding.session_id),
            binding=binding,
            req_1h=req_1h,
        )
        metered = False
        try:
            async with (
                asyncio.timeout(self._timeout),
                httpx.AsyncClient(
                    follow_redirects=False,
                    trust_env=False,
                    timeout=httpx.Timeout(self._timeout, connect=15.0),
                ) as client,
                client.stream("POST", url, content=rewritten, headers=headers) as resp,
            ):
                body_bytes = await self._stream_bounded_body(resp, decoded_chunks, meter=meter)
                metered = True
                usage = meter.finalize(body_bytes, basis="exact_proxy")
                ct = resp.headers.get("content-type", "application/json")
                return ProxyResult(
                    resp.status_code, ct, self._scrub_response_bytes(body_bytes, api_key), usage
                )
        except asyncio.CancelledError, TimeoutError, ValidationError:
            if not metered:
                meter.finalize_partial_safe(decoded_chunks)
            raise
        except (httpx.HTTPError, httpx.StreamError) as exc:
            if not metered:
                meter.finalize_partial_safe(decoded_chunks)
            safe_msg = SecretScrubber((api_key,)).scrub_text(self._scrubber.scrub_text(str(exc)))
            raise ValidationError(
                "llm_upstream_error", f"LLM upstream failed: {safe_msg}"
            ) from None
        finally:
            if current_task is not None:
                with self._lock:
                    if (grp := self._inflight.get(binding.session_id)) is not None:
                        grp.discard(current_task)
                        if not grp:
                            self._inflight.pop(binding.session_id, None)
