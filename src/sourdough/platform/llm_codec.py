"""Pure zero-I/O LLM rate cards, exact-micro cost math, request policy, and usage/SSE codecs."""

from __future__ import annotations

import json
import pathlib
import re
import urllib.parse
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from sourdough.domain.errors import (
    PayloadTooLargeError,
    PolicyDeniedError,
    SourdoughError,
    ValidationError,
)
from sourdough.domain.policy import parse_connector_base_url

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

ProviderName = Literal["openai", "anthropic", "google"]
MODEL_RATES_PATH: Final[pathlib.Path] = pathlib.Path(__file__).with_name("model_rates.json")
MODEL_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}\Z")
_PositiveInt = Annotated[int, Field(ge=1)]
_RateMultiplier = Annotated[int, Field(ge=10)]


class ModelRate(BaseModel):
    """Exact integer USD micro-units per 1,000,000 tokens (+ optional long-context tier)."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    input_micros_per_1m: int = Field(ge=0)
    cached_input_micros_per_1m: int = Field(ge=0)
    cache_creation_input_micros_per_1m: int = Field(ge=0)
    output_micros_per_1m: int = Field(ge=0)
    cache_creation_1h_input_micros_per_1m: int | None = Field(default=None, ge=0)
    long_context: tuple[_PositiveInt, _RateMultiplier, _RateMultiplier, _RateMultiplier] | None = (
        None
    )


def _load_default_model_rates() -> Mapping[str, ModelRate]:
    parsed = TypeAdapter(dict[str, ModelRate]).validate_json(
        MODEL_RATES_PATH.read_text(encoding="utf-8")
    )
    if not parsed:
        raise ValueError("model_rates.json must contain at least one model rate.")
    for name in parsed:
        if not MODEL_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid model name in model_rates.json: {name!r}")
    return MappingProxyType(parsed)


DEFAULT_MODEL_RATES: Final[Mapping[str, ModelRate]] = _load_default_model_rates()

PROVIDER_DEFAULT_BASE_URLS: Final[Mapping[ProviderName, str]] = MappingProxyType(
    {
        "openai": "https://api.openai.com",
        "anthropic": "https://api.anthropic.com",
        "google": "https://generativelanguage.googleapis.com",
    }
)
_OPENAI_ALLOWED_PATHS: Final[frozenset[str]] = frozenset({"/v1/responses", "/v1/chat/completions"})
_ANTHROPIC_ALLOWED_PATHS: Final[frozenset[str]] = frozenset({"/v1/messages"})
_GOOGLE_MODEL_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"^/v1(?:beta)?/models/([A-Za-z0-9._-]+):(generateContent|streamGenerateContent)\Z"
)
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
_MAX_URL_SCAN_DEPTH: Final[int] = 64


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


def _is_data_uri(val: object) -> bool:
    return isinstance(val, str) and val.strip().lower().startswith("data:")


def _dicts(node: object) -> list[dict[str, object]]:
    if isinstance(node, list):
        return [x for x in node if isinstance(x, dict)]
    return [node] if isinstance(node, dict) else []


def _walk_bounded_dicts(
    root: object, child_keys: Callable[[dict[str, object]], tuple[object, ...]]
) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    stack: list[tuple[object, int]] = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > _MAX_URL_SCAN_DEPTH:
            raise ValidationError("payload_too_deep", "LLM request JSON exceeds max nesting depth.")
        if isinstance(cur, list):
            stack.extend((elem, depth + 1) for elem in cur if elem is not None)
        elif isinstance(cur, dict):
            out.append(cur)
            stack.extend((child, depth + 1) for child in child_keys(cur) if child is not None)
    return out


def _reject_openai_remote_urls(node: object) -> None:
    for d in _walk_bounded_dicts(
        node, lambda item: (item.get("content"), item.get("output"), item.get("file"))
    ):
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


def _reject_anthropic_remote_urls(node: object) -> None:
    for d in _walk_bounded_dicts(node, lambda item: (item.get("content"),)):
        src = d.get("source")
        if isinstance(src, dict) and (src.get("type") == "url" or src.get("url") is not None):
            raise PolicyDeniedError("remote_content_url_denied", "Anthropic URL source denied.")
        if d.get("type") in {"image", "document", "url"} and d.get("url") is not None:
            raise PolicyDeniedError("remote_content_url_denied", "Anthropic remote url denied.")


def _google_children(item: dict[str, object]) -> tuple[object, ...]:
    return (item.get("parts"), item.get("functionResponse"), item.get("function_response"))


def _reject_google_remote_urls(node: object) -> None:
    for d in _walk_bounded_dicts(node, _google_children):
        if d.get("fileData") is not None or d.get("file_data") is not None:
            raise PolicyDeniedError("remote_content_url_denied", "Gemini fileData is denied.")


def reject_remote_content_urls(provider: ProviderName, payload: dict[str, object]) -> None:
    """Reject provider-fetched remote media/document URLs that bypass outbound egress controls."""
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


def validate_upstream_base_url(raw_url: str) -> str:
    """Validate and canonicalize an LLM upstream base URL without path, query, or fragment."""
    try:
        scheme, host, port, base_path = parse_connector_base_url(raw_url)
    except SourdoughError as exc:
        raise ValidationError(
            "invalid_upstream_url", f"Invalid upstream base URL: {raw_url!r}"
        ) from exc
    if base_path:
        raise ValidationError("invalid_upstream_url", f"Invalid upstream base URL: {raw_url!r}")
    host_fmt = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    netloc = host_fmt if port == default_port else f"{host_fmt}:{port}"
    return f"{scheme}://{netloc}"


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


def _check_openai_ttl(raw_ttl: object) -> None:
    if raw_ttl not in {None, "in_memory", "in-memory"}:
        raise PolicyDeniedError(
            "unsupported_cache_retention", f"Unsupported cache TTL: {raw_ttl!r}"
        )


def _inspect_openai_cache_controls(payload: dict[str, object]) -> None:
    _check_openai_ttl(payload.get("prompt_cache_retention"))
    if (pco := payload.get("prompt_cache_options")) is not None:
        if not isinstance(pco, dict):
            raise ValidationError("invalid_cache_control", "prompt_cache_options must be dict.")
        _check_openai_ttl(pco.get("ttl"))
        _check_openai_ttl(pco.get("retention"))
    items = (
        payload.get("input") if isinstance(payload.get("input"), list) else payload.get("messages")
    )
    for it in _dicts(items):
        for blk in _dicts(it.get("content")):
            if (bp := blk.get("prompt_cache_breakpoint")) is not None:
                if not isinstance(bp, dict):
                    raise ValidationError(
                        "invalid_cache_control", "prompt_cache_breakpoint must be dict."
                    )
                _check_openai_ttl(bp.get("ttl"))
                _check_openai_ttl(bp.get("retention"))


def _enforce_openai_body_policy(clean_path: str, payload: dict[str, object]) -> None:
    if (tier := payload.get("service_tier")) not in {None, "default", "auto"}:
        raise PolicyDeniedError("unpriced_service_tier", f"Unpriced service_tier={tier!r}.")
    _inspect_openai_cache_controls(payload)
    payload["store"] = False
    if clean_path == "/v1/responses":
        if payload.get("background") is True:
            raise PolicyDeniedError("background_mode_denied", "background=true denied under ZDR.")
    elif payload.get("stream") is True:
        raw_opts = payload.get("stream_options")
        opts = dict(raw_opts) if isinstance(raw_opts, dict) else {}
        opts["include_usage"] = True
        payload["stream_options"] = opts


def _reject_hosted_provider_tools(provider: ProviderName, payload: dict[str, object]) -> None:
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
        if provider == "google":
            if any(k not in {"functionDeclarations", "function_declarations"} for k in tool):
                raise PolicyDeniedError("provider_hosted_tool_denied", "Google hosted tool denied.")
        elif (tt := tool.get("type")) not in {None, "function", "custom"}:
            raise PolicyDeniedError("provider_hosted_tool_denied", f"Hosted tool {tt!r} denied.")


def _check_cc(cc: object) -> bool:
    if cc is None:
        return False
    if not isinstance(cc, dict):
        raise ValidationError("invalid_cache_control", "cache_control must be an object.")
    if cc.get("type") not in {None, "ephemeral"}:
        raise PolicyDeniedError("unsupported_cache_type", f"Bad type={cc.get('type')!r}.")
    if (ttl := cc.get("ttl")) not in {None, "5m", "1h"}:
        raise PolicyDeniedError("unsupported_cache_ttl", f"Unsupported ttl={ttl!r}.")
    return ttl == "1h"


def _check_block_cc(blocks: object, *, nested: bool) -> bool:
    has_1h = False
    for blk in _dicts(blocks):
        if "cache_control" in blk:
            has_1h = _check_cc(blk["cache_control"]) or has_1h
        if nested and blk.get("type") == "tool_result":
            has_1h = _check_block_cc(blk.get("content"), nested=False) or has_1h
    return has_1h


def _inspect_anthropic_cache_controls(payload: dict[str, object]) -> bool:
    has_1h = _check_cc(payload.get("cache_control"))
    for k in ("system", "tools"):
        has_1h = _check_block_cc(payload.get(k), nested=False) or has_1h
    for msg in _dicts(payload.get("messages")):
        has_1h = _check_block_cc(msg.get("content"), nested=True) or has_1h
    return has_1h


def prepare_inference_json_body(
    *,
    provider: ProviderName,
    pinned_model: str,
    clean_path: str,
    raw_body: bytes,
) -> tuple[bytes, bool]:
    """Validate finite JSON body, enforce model pinning/ZDR/cache/tool rules, and re-serialize."""
    if len(raw_body) > _MAX_REQUEST_BYTES:
        raise PayloadTooLargeError("request_too_large", "LLM proxy request exceeds 10 MiB.")
    try:
        payload = json.loads(raw_body.decode("utf-8"), parse_constant=_reject_non_finite)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ValidationError("invalid_json", "LLM proxy requires valid finite JSON.") from exc
    if not isinstance(payload, dict):
        raise ValidationError("invalid_json", "LLM proxy request JSON must be an object.")
    _reject_hosted_provider_tools(provider, payload)
    reject_remote_content_urls(provider, payload)
    req_1h = False
    if provider in {"openai", "anthropic"}:
        if (rm := payload.get("model")) is not None and rm != pinned_model:
            raise PolicyDeniedError(
                "model_pin_violation", f"Model {rm!r} violates {pinned_model!r}."
            )
        payload["model"] = pinned_model
    if provider == "anthropic":
        req_1h = _inspect_anthropic_cache_controls(payload)
    elif provider == "openai":
        _enforce_openai_body_policy(clean_path, payload)
    return json.dumps(payload, separators=(",", ":"), allow_nan=False).encode(), req_1h


def build_upstream_headers(
    *, provider: ProviderName, api_key: str, caller_headers: Mapping[str, str]
) -> dict[str, str]:
    """Filter caller headers against provider allowlists and inject server-side API credentials."""
    if len(caller_headers) > _MAX_CALLER_HEADERS:
        raise ValidationError("too_many_headers", "Excessive caller headers rejected.")
    allowed = _ANTHROPIC_ALLOW_HEADERS if provider == "anthropic" else _COMMON_ALLOW_HEADERS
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
    if provider == "openai":
        out["authorization"] = f"Bearer {api_key}"
    elif provider == "anthropic":
        out["x-api-key"] = api_key
        out.setdefault("anthropic-version", "2023-06-01")
    else:
        out["x-goog-api-key"] = api_key
    return out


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


def extract_usage_from_obj(provider: ProviderName, payload: object) -> UsageCounts | None:
    """Extract normalized `UsageCounts` from a provider response or SSE event object."""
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


def merge_usage(a: UsageCounts | None, b: UsageCounts | None) -> UsageCounts | None:
    """Monotonically merge two cumulative `UsageCounts` snapshots."""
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


def parse_sse_block_json(block: str) -> tuple[bool, object | None]:
    """Parse one decoded SSE event block into `(is_done, json_payload)`."""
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


def apply_anthropic_1h_fallback(
    provider: ProviderName, c: UsageCounts, *, requested_1h_cache: bool
) -> tuple[UsageCounts, bool]:
    """Conservatively price ambiguous Anthropic 1h cache writes at the 1h tier."""
    if provider == "anthropic" and requested_1h_cache and not c.bd and c.cw > 0:
        return replace(c, c1h=c.cw, unk=True), True
    return c, False


def extract_json_body_usage(
    provider: ProviderName, raw_body: bytes, *, requested_1h_cache: bool
) -> tuple[UsageCounts | None, bool]:
    """Extract `(counts, is_exact)` from a complete non-SSE JSON response body."""
    if not (text := raw_body.decode("utf-8", errors="ignore").strip()):
        return None, False
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError, RecursionError:
        return None, False
    if isinstance(parsed, dict):
        counts, ok = extract_usage_from_obj(provider, parsed), parsed.get("error") is None
    elif isinstance(parsed, list):
        counts = None
        for item in parsed:
            counts = merge_usage(counts, extract_usage_from_obj(provider, item))
        ok = not any(isinstance(it, dict) and it.get("error") is not None for it in parsed)
    else:
        return None, False
    if counts is not None:
        counts, dg = apply_anthropic_1h_fallback(
            provider, counts, requested_1h_cache=requested_1h_cache
        )
        ok = ok and not (counts.unk or dg)
    return counts, ok


def find_sse_separator(buf: bytearray, start: int = 0) -> tuple[int, int] | None:
    """Locate the earliest blank-line SSE frame separator (`LF-LF` or `CRLF-CRLF`) in `buf`."""
    lf_i, crlf_i = buf.find(b"\n\n", start), buf.find(b"\r\n\r\n", start)
    if lf_i < 0 and crlf_i < 0:
        return None
    if crlf_i >= 0 and (lf_i < 0 or crlf_i < lf_i):
        return crlf_i, 4
    return lf_i, 2


def _utf8_len(val: object) -> int:
    return len(val.encode("utf-8")) if isinstance(val, str) else 0


def extract_sse_delta_bytes(evt: object) -> int:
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
