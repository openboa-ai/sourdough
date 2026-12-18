"""Zero-secret, zero-mutation streaming `LlmBudgetProxy` with SSE Stream-Tee metering."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import secrets
import threading
import urllib.parse
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

import httpx

from sourdough.domain.errors import (
    BudgetExceededError,
    ExternalGatewayError,
    ForbiddenError,
    UnauthorizedError,
    ValidationError,
)
from sourdough.domain.types import TokenUsage
from sourdough.platform.egress.pricing import calculate_cost_micros
from sourdough.platform.egress.ssrf import SsrfPolicy, build_pinned_async_client

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

    from sourdough.domain.types import CostBasis
    from sourdough.platform.secrets import SecretScrubber

PROVIDER_BASE_URLS: Final[MappingProxyType[str, str]] = MappingProxyType(
    {
        "openai": "https://api.openai.com",
        "anthropic": "https://api.anthropic.com",
        "google": "https://generativelanguage.googleapis.com",
    }
)
PROVIDER_ALLOWED_HOSTS: Final[MappingProxyType[str, tuple[str, ...]]] = MappingProxyType(
    {
        "openai": ("api.openai.com",),
        "anthropic": ("api.anthropic.com",),
        "google": ("generativelanguage.googleapis.com",),
    }
)
_GOOGLE_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"^v1beta/models/([A-Za-z0-9._-]+):(?:generateContent|streamGenerateContent|countTokens)\Z"
)
_ALLOWED_INFERENCE_PATHS: Final[MappingProxyType[str, frozenset[str]]] = MappingProxyType(
    {
        "openai": frozenset({"v1/responses", "v1/chat/completions"}),
        "anthropic": frozenset({"v1/messages", "v1/messages/count_tokens"}),
    }
)
_MAX_TAP_JSON_BYTES: Final[int] = 16 * 1024 * 1024
_MAX_SSE_LINE_BYTES: Final[int] = 1024 * 1024
_PROVIDER_PASSTHROUGH_HEADERS: Final[MappingProxyType[str, frozenset[str]]] = MappingProxyType(
    {
        "openai": frozenset({"accept", "openai-beta"}),
        "anthropic": frozenset({"accept", "anthropic-beta", "anthropic-version"}),
        "google": frozenset({"accept"}),
    }
)


@dataclass(frozen=True, slots=True)
class RegisteredProxyGrant:
    """Ephemeral per-`Run` LLM proxy token bound to provider, ceiling, and optional models."""

    token: str
    run_id: str
    work_id: str
    agent_id: str
    provider: str
    model: str
    secret_plaintext: str
    budget_remaining_micros: int
    shared_scopes: tuple[tuple[str, int, int], ...] = ()  # (scope_key, cap_micros, db_settled)
    allowed_models: tuple[str, ...] = ()  # Empty = any valid model on grant.provider


@dataclass(frozen=True, slots=True)
class ProxyResponse:
    """Collected metered upstream inference response (convenience wrapper over streaming)."""

    status_code: int
    content_type: str
    body_bytes: bytes
    usage: TokenUsage
    cost_micros: int | None
    cost_basis: CostBasis


@dataclass(slots=True)
class StreamedProxyResponse:
    """Live passthrough streaming response with passive Stream-Tee usage settlement."""

    status_code: int
    content_type: str
    body_iter: AsyncIterator[bytes]
    aclose: Callable[[], Awaitable[None]]


def _is_inference_path_allowed(provider: str, path: str) -> bool:
    clean = path.lstrip("/")
    if provider == "google":
        return _GOOGLE_PATH_RE.fullmatch(clean) is not None
    allowed = _ALLOWED_INFERENCE_PATHS.get(provider)
    return allowed is not None and clean in allowed


def _is_token_count_path(provider: str, path: str) -> bool:
    clean = path.lstrip("/")
    if provider == "anthropic":
        return clean == "v1/messages/count_tokens"
    if provider == "google":
        return clean.endswith(":countTokens")
    return False


def _inject_provider_auth(provider: str, secret: str) -> dict[str, str]:
    if provider == "openai":
        return {"Authorization": f"Bearer {secret}"}
    if provider == "anthropic":
        return {"x-api-key": secret}
    if provider == "google":
        return {"x-goog-api-key": secret}
    raise ForbiddenError("unsupported_llm_provider", f"Unsupported LLM provider: {provider!r}")


def _parse_json_request(body_bytes: bytes) -> dict[str, object]:
    try:
        parsed = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(
            "invalid_llm_request", "LLM request body must be a JSON object."
        ) from exc
    if not isinstance(parsed, dict):
        raise ValidationError("invalid_llm_request", "LLM request body must be a JSON object.")
    return parsed


def _resolve_requested_model(
    *,
    provider: str,
    inference_path: str,
    payload: dict[str, object],
    grant: RegisteredProxyGrant,
) -> str:
    clean = inference_path.lstrip("/")
    if provider == "google":
        match = _GOOGLE_PATH_RE.fullmatch(clean)
        req_model = match.group(1) if match else ""
    else:
        raw = payload.get("model")
        req_model = raw.strip() if isinstance(raw, str) else ""
    if not req_model:
        raise ValidationError("missing_model", "LLM request must specify a non-empty model.")
    if grant.allowed_models and req_model not in grant.allowed_models:
        raise ForbiddenError(
            "proxy_model_mismatch",
            f"Model {req_model!r} is not in allowed models {grant.allowed_models!r}.",
        )
    return req_model


def _merge_usage(
    a: TokenUsage,
    a_cache_write: int,
    b: TokenUsage,
    b_cache_write: int,
) -> tuple[TokenUsage, int]:
    if b.input_tokens > a.input_tokens or (
        b.input_tokens == a.input_tokens
        and (b.cached_input_tokens + b_cache_write) > (a.cached_input_tokens + a_cache_write)
    ):
        in_tok, cached_tok, cw_tok = b.input_tokens, b.cached_input_tokens, b_cache_write
    else:
        in_tok, cached_tok, cw_tok = a.input_tokens, a.cached_input_tokens, a_cache_write
    return (
        TokenUsage(
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            output_tokens=max(a.output_tokens, b.output_tokens),
        ),
        cw_tok,
    )


def _extract_usage_and_model(
    payload: object,
    *,
    provider: str | None = None,
) -> tuple[TokenUsage, int, str | None]:
    if isinstance(payload, list):
        merged = TokenUsage()
        merged_cw = 0
        found_model: str | None = None
        for item in payload:
            u, cw, m = _extract_usage_and_model(item, provider=provider)
            merged, merged_cw = _merge_usage(merged, merged_cw, u, cw)
            if m:
                found_model = m
        return merged, merged_cw, found_model
    if not isinstance(payload, dict):
        return TokenUsage(), 0, None
    merged = TokenUsage()
    merged_cw = 0
    raw_model = payload.get("model")
    found_model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
    for nested_key in ("response", "message"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            u, cw, m = _extract_usage_and_model(nested, provider=provider)
            merged, merged_cw = _merge_usage(merged, merged_cw, u, cw)
            if m and not found_model:
                found_model = m
    usage = payload.get("usage") or payload.get("usageMetadata")
    if not isinstance(usage, dict):
        return merged, merged_cw, found_model
    inp = max(
        0,
        int(
            usage.get("input_tokens")
            or usage.get("prompt_tokens")
            or usage.get("promptTokenCount")
            or 0
        ),
    )
    out = max(
        0,
        int(
            usage.get("output_tokens")
            or usage.get("completion_tokens")
            or usage.get("candidatesTokenCount")
            or 0
        ),
    )
    cached = max(
        0,
        int(usage.get("cache_read_input_tokens") or usage.get("cachedContentTokenCount") or 0),
    )
    cache_write = max(0, int(usage.get("cache_creation_input_tokens") or 0))
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
    if isinstance(details, dict) and cached == 0:
        cached = max(0, int(details.get("cached_tokens") or 0))
    # Anthropic Messages API reports `input_tokens` disjoint from cache read/creation tokens;
    # normalize to total input tokens so `genai-prices` prices cache hits accurately.
    total_in = inp + cached + cache_write if provider == "anthropic" else inp
    direct = TokenUsage(
        input_tokens=total_in,
        cached_input_tokens=cached,
        output_tokens=out,
    )
    final_usage, final_cw = _merge_usage(merged, merged_cw, direct, cache_write)
    return final_usage, final_cw, found_model


_TERMINAL_SSE_TYPES: Final[frozenset[str]] = frozenset(
    {"message_stop", "response.completed", "response.incomplete"}
)


class _StreamUsageTap:
    """Passive zero-buffering Stream-Tee extracting authoritative usage & model in flight."""

    def __init__(self, *, is_sse: bool, provider: str) -> None:
        self._is_sse = is_sse
        self._provider = provider
        self._sse_buf = bytearray()
        self._json_buf = bytearray()
        self._json_overflow = False
        self.usage = TokenUsage()
        self.cache_write_tokens = 0
        self.model: str | None = None
        self.saw_terminal_event = False

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self._is_sse:
            self._feed_sse(chunk)
            return
        if not self._json_overflow:
            if len(self._json_buf) + len(chunk) <= _MAX_TAP_JSON_BYTES:
                self._json_buf.extend(chunk)
            else:
                self._json_overflow = True
                self._json_buf.clear()

    def _feed_sse(self, chunk: bytes) -> None:
        self._sse_buf.extend(chunk)
        while True:
            nl = self._sse_buf.find(b"\n")
            if nl == -1:
                if len(self._sse_buf) > _MAX_SSE_LINE_BYTES:
                    self._sse_buf.clear()
                return
            raw_line = bytes(self._sse_buf[:nl])
            del self._sse_buf[: nl + 1]
            self._parse_sse_line(raw_line)

    def _parse_sse_line(self, raw_line: bytes) -> None:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line.startswith("data:"):
            return
        data_str = line[5:].strip()
        if not data_str:
            return
        if data_str == "[DONE]":
            self.saw_terminal_event = True
            return
        try:
            frame = json.loads(data_str)
        except json.JSONDecodeError:
            return
        if isinstance(frame, dict) and frame.get("type") in _TERMINAL_SSE_TYPES:
            self.saw_terminal_event = True
        u, cw, m = _extract_usage_and_model(frame, provider=self._provider)
        self.usage, self.cache_write_tokens = _merge_usage(
            self.usage, self.cache_write_tokens, u, cw
        )
        if m:
            self.model = m

    def finalize(self) -> tuple[TokenUsage, int, str | None, bool]:
        if self._is_sse:
            if self._sse_buf:
                self._parse_sse_line(bytes(self._sse_buf))
                self._sse_buf.clear()
        elif not self._json_overflow and self._json_buf:
            try:
                parsed = json.loads(self._json_buf.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                pass
            else:
                u, cw, m = _extract_usage_and_model(parsed, provider=self._provider)
                self.usage, self.cache_write_tokens = _merge_usage(
                    self.usage, self.cache_write_tokens, u, cw
                )
                if m:
                    self.model = m
            self._json_buf.clear()
        has_usage = (
            self.usage.input_tokens > 0
            or self.usage.output_tokens > 0
            or self.usage.cached_input_tokens > 0
            or self.cache_write_tokens > 0
        )
        return self.usage, self.cache_write_tokens, self.model, has_usage


def _sanitize_query_string(query_string: str) -> str:
    if not query_string:
        return ""
    pairs = urllib.parse.parse_qsl(query_string, keep_blank_values=False)
    safe_pairs: list[tuple[str, str]] = []
    for k, v in pairs:
        if k.lower() in {"key", "api_key", "apikey", "access_token"}:
            raise ForbiddenError("forbidden_query_param", f"Query parameter {k!r} is forbidden.")
        safe_pairs.append((k, v))
    return urllib.parse.urlencode(safe_pairs)


def _filter_passthrough_headers(
    provider: str, extra_headers: Mapping[str, str] | None
) -> dict[str, str]:
    allowed = _PROVIDER_PASSTHROUGH_HEADERS.get(provider, frozenset())
    if not extra_headers or not allowed:
        return {}
    out: dict[str, str] = {}
    for k, v in extra_headers.items():
        low = k.lower().strip()
        if low in allowed and v and all(32 <= ord(c) < 127 for c in v):
            out[low] = v
    return out


def _build_upstream_headers(
    provider: str, secret: str, extra_headers: Mapping[str, str] | None
) -> dict[str, str]:
    defaults: dict[str, str] = (
        {"anthropic-version": "2023-06-01"} if provider == "anthropic" else {}
    )
    return {
        **defaults,
        **_filter_passthrough_headers(provider, extra_headers),
        "Content-Type": "application/json",
        **_inject_provider_auth(provider, secret),
    }


def _schedule_close_callbacks(
    callbacks: tuple[Callable[[], Awaitable[None]], ...],
    bg_tasks: set[asyncio.Task[object]],
) -> None:
    if not callbacks:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _run_close(fn: Callable[[], Awaitable[None]]) -> None:
        await fn()

    for cb in callbacks:
        task: asyncio.Task[object] = loop.create_task(_run_close(cb))
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)


async def _close_stream_quietly(
    stream_cm: contextlib.AbstractAsyncContextManager[httpx.Response],
    client: httpx.AsyncClient,
) -> None:
    with contextlib.suppress(httpx.HTTPError, OSError, RuntimeError, asyncio.CancelledError):
        await stream_cm.__aexit__(None, None, None)
    with contextlib.suppress(httpx.HTTPError, OSError, RuntimeError, asyncio.CancelledError):
        await client.aclose()


class LlmBudgetProxy:
    """Thin zero-secret streaming LLM proxy with `0ms` kill switch and Stream-Tee metering."""

    def __init__(
        self,
        *,
        ssrf_policy: SsrfPolicy,
        scrubber: SecretScrubber,
        base_url_overrides: dict[str, str] | None = None,
        on_usage: Callable[[str, TokenUsage, int | None, CostBasis], None] | None = None,
    ) -> None:
        """Initialize proxy with SSRF policy, scrubber, and optional test base URL overrides."""
        self._ssrf_policy = ssrf_policy
        self._scrubber = scrubber
        self._overrides = dict(base_url_overrides or {})
        self._on_usage = on_usage
        self._lock = threading.RLock()
        self._grants_by_token: dict[str, RegisteredProxyGrant] = {}
        self._token_by_run: dict[str, str] = {}
        self._spent_by_run: dict[str, int] = {}
        self._unpriced_by_run: dict[str, bool] = {}
        self._blocked_unpriceable_runs: set[str] = set()
        self._usage_by_run: dict[str, TokenUsage] = {}
        self._drain_remaining_by_run: dict[str, int] = {}
        self._inflight_tasks: dict[str, set[asyncio.Task[object]]] = {}
        self._unstarted_closes: dict[str, set[Callable[[], Awaitable[None]]]] = {}
        self._bg_close_tasks: set[asyncio.Task[object]] = set()
        self._run_scopes: dict[str, tuple[str, ...]] = {}
        self._scope_cap: dict[str, int] = {}
        self._scope_db_settled: dict[str, int] = {}
        self._scope_live_spent: dict[str, int] = {}

    def register_run(self, grant: RegisteredProxyGrant) -> None:
        """Register an active ephemeral LLM proxy grant for one `Run`."""
        with self._lock:
            self._grants_by_token[grant.token] = grant
            self._token_by_run[grant.run_id] = grant.token
            self._spent_by_run[grant.run_id] = 0
            self._unpriced_by_run[grant.run_id] = False
            self._blocked_unpriceable_runs.discard(grant.run_id)
            self._usage_by_run[grant.run_id] = TokenUsage()
            self._drain_remaining_by_run.pop(grant.run_id, None)
            scope_keys: list[str] = []
            for scope_key, cap_micros, db_settled in grant.shared_scopes:
                scope_keys.append(scope_key)
                self._scope_cap[scope_key] = cap_micros
                self._scope_db_settled[scope_key] = max(
                    self._scope_db_settled.get(scope_key, 0), db_settled
                )
            self._run_scopes[grant.run_id] = tuple(scope_keys)

    def set_drain_limit(self, run_id: str, *, remaining_calls: int = 1) -> None:
        """Cap remaining proxied LLM calls during graceful post-settlement drain."""
        with self._lock:
            if run_id in self._token_by_run:
                self._drain_remaining_by_run[run_id] = max(0, remaining_calls)

    def unsettled_scope_committed(self, scope_key: str) -> int:
        """Return live unsettled actual spend micros across active runs on `scope_key`."""
        with self._lock:
            return self._scope_live_spent.get(scope_key, 0)

    def mark_run_settled(self, run_id: str) -> None:
        """Move `run_id`'s live spend from unsettled counters into settled baseline after DB tx."""
        with self._lock:
            scopes = self._run_scopes.pop(run_id, ())
            spent = self._spent_by_run.get(run_id, 0)
            for scope_key in scopes:
                self._scope_live_spent[scope_key] = max(
                    0, self._scope_live_spent.get(scope_key, 0) - spent
                )
                self._scope_db_settled[scope_key] = self._scope_db_settled.get(scope_key, 0) + spent

    def revoke_run(self, run_id: str) -> None:
        """Revoke one run's token and cancel any in-flight upstream streams in `0ms`."""
        with self._lock:
            token = self._token_by_run.pop(run_id, None)
            if token is not None:
                self._grants_by_token.pop(token, None)
            self._drain_remaining_by_run.pop(run_id, None)
            self._blocked_unpriceable_runs.discard(run_id)
            tasks = tuple(self._inflight_tasks.get(run_id, ()))
            unstarted = tuple(self._unstarted_closes.pop(run_id, ()))
        for task in tasks:
            task.cancel()
        _schedule_close_callbacks(unstarted, self._bg_close_tasks)

    def revoke_all(self) -> None:
        """Revoke every active LLM proxy token and sever all streams in `0ms` (`Company Pause`)."""
        with self._lock:
            self._grants_by_token.clear()
            self._token_by_run.clear()
            self._drain_remaining_by_run.clear()
            self._blocked_unpriceable_runs.clear()
            tasks = [t for group in self._inflight_tasks.values() for t in group]
            unstarted = tuple(cb for group in self._unstarted_closes.values() for cb in group)
            self._unstarted_closes.clear()
        for task in tasks:
            task.cancel()
        _schedule_close_callbacks(unstarted, self._bg_close_tasks)

    async def flush_run_streams(self, run_id: str, *, timeout_seconds: float = 1.0) -> None:
        """Await/cancel lingering proxy streams for an exited run so tapped usage settles."""
        current = asyncio.current_task()
        with self._lock:
            tasks = tuple(t for t in self._inflight_tasks.get(run_id, ()) if t is not current)
            unstarted = tuple(self._unstarted_closes.pop(run_id, ()))
        if unstarted:
            await asyncio.gather(*(cb() for cb in unstarted), return_exceptions=True)
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=min(0.05, max(0.0, timeout_seconds)))
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.wait(pending, timeout=max(0.0, timeout_seconds))

    def get_run_telemetry(self, run_id: str) -> tuple[TokenUsage, int | None, bool]:
        """Return `(TokenUsage, spent_micros_or_none, has_unpriced)` observed by the proxy."""
        with self._lock:
            unpriced = self._unpriced_by_run.get(run_id, False)
            spent = self._spent_by_run.get(run_id, 0)
            return (
                self._usage_by_run.get(run_id, TokenUsage()),
                None if unpriced else spent,
                unpriced,
            )

    def _authenticate(self, raw_token: str, provider: str) -> RegisteredProxyGrant:
        with self._lock:
            for tok, grant in self._grants_by_token.items():
                if secrets.compare_digest(tok, raw_token):
                    if grant.provider != provider:
                        raise ForbiddenError(
                            "proxy_provider_mismatch",
                            f"Token pinned to {grant.provider!r}, got {provider!r}.",
                        )
                    return grant
        raise UnauthorizedError("invalid_llm_proxy_token", "Invalid or revoked LLM proxy token.")

    def _admit_request(self, grant: RegisteredProxyGrant, *, is_token_count: bool) -> None:
        with self._lock:
            if grant.run_id in self._drain_remaining_by_run:
                rem_calls = self._drain_remaining_by_run[grant.run_id]
                if rem_calls <= 0:
                    raise UnauthorizedError(
                        "run_draining", "Run is draining after settlement; no further LLM calls."
                    )
                if not is_token_count:
                    self._drain_remaining_by_run[grant.run_id] = rem_calls - 1
            if is_token_count:
                return
            if grant.run_id in self._blocked_unpriceable_runs:
                raise BudgetExceededError(
                    "unpriceable_usage_blocked",
                    "Run blocked after unpriceable usage prevented budget deduction.",
                )
            spent = self._spent_by_run.get(grant.run_id, 0)
            available = grant.budget_remaining_micros - spent
            for scope_key in self._run_scopes.get(grant.run_id, ()):
                s_cap = self._scope_cap.get(scope_key, 0)
                s_used = self._scope_db_settled.get(scope_key, 0) + self._scope_live_spent.get(
                    scope_key, 0
                )
                available = min(available, s_cap - s_used)
            if grant.budget_remaining_micros <= 0 or available <= 0:
                raise BudgetExceededError("run_budget_exhausted", "Run LLM budget ceiling reached.")

    def _settle_stream_usage(
        self,
        grant: RegisteredProxyGrant,
        *,
        usage: TokenUsage,
        cache_write_tokens: int = 0,
        has_usage: bool,
        model_for_pricing: str,
        status_code: int,
        is_token_count: bool,
        incomplete_stream: bool = False,
    ) -> tuple[TokenUsage, int | None, CostBasis]:
        if is_token_count:
            return TokenUsage(), 0, "exact_proxy"
        unpriceable_shape = False
        if (incomplete_stream or not has_usage) and 200 <= status_code < 300:
            cost_micros: int | None = None
            basis: CostBasis = "unpriced_tokens"
        elif not has_usage:
            cost_micros, basis = 0, "exact_proxy"
        else:
            try:
                cost_micros, basis = calculate_cost_micros(
                    model=model_for_pricing,
                    provider=grant.provider,
                    usage=usage,
                    cache_write_tokens=cache_write_tokens,
                    exact_source=True,
                )
            except ValueError:
                cost_micros, basis = None, "unpriced_tokens"
                unpriceable_shape = True
        with self._lock:
            prev = self._usage_by_run.get(grant.run_id, TokenUsage())
            self._usage_by_run[grant.run_id] = TokenUsage(
                input_tokens=prev.input_tokens + usage.input_tokens,
                cached_input_tokens=prev.cached_input_tokens + usage.cached_input_tokens,
                output_tokens=prev.output_tokens + usage.output_tokens,
            )
            if cost_micros is not None:
                self._spent_by_run[grant.run_id] = (
                    self._spent_by_run.get(grant.run_id, 0) + cost_micros
                )
                for scope_key in self._run_scopes.get(grant.run_id, ()):
                    self._scope_live_spent[scope_key] = (
                        self._scope_live_spent.get(scope_key, 0) + cost_micros
                    )
            else:
                self._unpriced_by_run[grant.run_id] = True
                if unpriceable_shape:
                    self._blocked_unpriceable_runs.add(grant.run_id)
        if self._on_usage is not None and (has_usage or cost_micros is None):
            self._on_usage(grant.run_id, usage, cost_micros, basis)
        return usage, cost_micros, basis

    def _resolve_target(self, provider: str, inference_path: str) -> tuple[str, tuple[str, ...]]:
        base = self._overrides.get(provider) or PROVIDER_BASE_URLS.get(provider)
        if not base:
            raise ForbiddenError("unsupported_llm_provider", f"Unknown provider: {provider!r}")
        url = f"{base.rstrip('/')}/{inference_path.lstrip('/')}"
        if provider in self._overrides:
            override_host = (urllib.parse.urlsplit(base).hostname or "").strip().lower()
            return url, ((override_host,) if override_host else ())
        return url, PROVIDER_ALLOWED_HOSTS[provider]

    def _track_inflight_if_active(
        self,
        run_id: str,
        token: str,
        task: asyncio.Task[object] | None,
        *,
        drop_unstarted: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        with self._lock:
            if drop_unstarted is not None:
                unstarted = self._unstarted_closes.get(run_id)
                if unstarted is not None:
                    unstarted.discard(drop_unstarted)
            if self._token_by_run.get(run_id) != token:
                return False
            if task is not None:
                self._inflight_tasks.setdefault(run_id, set()).add(task)
            return True

    def _untrack_inflight(self, run_id: str, task: asyncio.Task[object] | None) -> None:
        if task is None:
            return
        with self._lock:
            group = self._inflight_tasks.get(run_id)
            if group is not None:
                group.discard(task)
                if not group:
                    self._inflight_tasks.pop(run_id, None)

    async def _open_upstream_stream(
        self,
        *,
        run_id: str,
        token: str,
        url: str,
        allowed_hosts: tuple[str, ...],
        body_bytes: bytes,
        headers: dict[str, str],
        timeout_seconds: float,
    ) -> tuple[
        httpx.AsyncClient,
        contextlib.AbstractAsyncContextManager[httpx.Response],
        httpx.Response,
    ]:
        client = build_pinned_async_client(
            allowed_hosts=allowed_hosts,
            policy=self._ssrf_policy,
            timeout_seconds=timeout_seconds,
        )
        stream_cm = client.stream("POST", url, content=body_bytes, headers=headers)
        connect_task = asyncio.current_task()
        if not self._track_inflight_if_active(run_id, token, connect_task):
            await client.aclose()
            raise UnauthorizedError(
                "invalid_llm_proxy_token", "Invalid or revoked LLM proxy token."
            )
        try:
            resp = await stream_cm.__aenter__()
        except httpx.HTTPError as exc:
            await client.aclose()
            raise ExternalGatewayError(
                "llm_upstream_error", self._scrubber.scrub_text(f"LLM upstream failure: {exc}")
            ) from exc
        except BaseException:
            await _close_stream_quietly(stream_cm, client)
            raise
        finally:
            self._untrack_inflight(run_id, connect_task)

        with self._lock:
            still_active = self._token_by_run.get(run_id) == token
        if not still_active:
            await _close_stream_quietly(stream_cm, client)
            raise UnauthorizedError(
                "invalid_llm_proxy_token", "LLM proxy token was revoked while connecting."
            )
        return client, stream_cm, resp

    def _make_stream_iterator(
        self,
        *,
        grant: RegisteredProxyGrant,
        resp: httpx.Response,
        close_once: Callable[[], Awaitable[None]],
        req_model: str,
        is_token_count: bool,
        raise_on_stream_error: bool,
        on_settled: Callable[[TokenUsage, int | None, CostBasis], None] | None,
    ) -> AsyncIterator[bytes]:
        status_code = resp.status_code
        content_type = resp.headers.get("content-type", "application/json")
        tap = _StreamUsageTap(
            is_sse=("text/event-stream" in content_type.lower()),
            provider=grant.provider,
        )

        async def _iter_chunks() -> AsyncIterator[bytes]:
            task = asyncio.current_task()
            active = self._track_inflight_if_active(
                grant.run_id, grant.token, task, drop_unstarted=close_once
            )
            if not active:
                await close_once()
                return
            settled_done = False
            stream_completed = False
            try:
                async for chunk in resp.aiter_bytes():
                    tap.feed(chunk)
                    yield chunk
                stream_completed = True
            except httpx.HTTPError as exc:
                msg = self._scrubber.scrub_text(f"LLM stream failure: {exc}")
                if raise_on_stream_error:
                    raise ExternalGatewayError("llm_upstream_error", msg) from exc
                raise ConnectionResetError(msg) from exc
            finally:
                if not settled_done:
                    settled_done = True
                    usage, cache_write_tokens, resp_model, has_usage = tap.finalize()
                    settled = self._settle_stream_usage(
                        grant,
                        usage=usage,
                        cache_write_tokens=cache_write_tokens,
                        has_usage=has_usage,
                        model_for_pricing=resp_model or req_model or grant.model,
                        status_code=status_code,
                        is_token_count=is_token_count,
                        incomplete_stream=not (stream_completed or tap.saw_terminal_event),
                    )
                    if on_settled is not None:
                        on_settled(*settled)
                await close_once()
                self._untrack_inflight(grant.run_id, task)

        return _iter_chunks()

    async def forward_stream(
        self,
        *,
        bearer_token: str,
        provider: str,
        inference_path: str,
        body_bytes: bytes,
        extra_headers: Mapping[str, str] | None = None,
        query_string: str = "",
        timeout_seconds: float = 300.0,
        raise_on_stream_error: bool = True,
        on_settled: Callable[[TokenUsage, int | None, CostBasis], None] | None = None,
    ) -> StreamedProxyResponse:
        """Stream unmodified inference request upstream and settle actual usage via Stream-Tee."""
        grant = self._authenticate(bearer_token, provider)
        if not _is_inference_path_allowed(provider, inference_path):
            raise ForbiddenError(
                "inference_path_forbidden",
                f"Path {inference_path!r} is not an allowlisted inference endpoint.",
            )
        is_token_count = _is_token_count_path(provider, inference_path)
        payload = _parse_json_request(body_bytes)
        req_model = _resolve_requested_model(
            provider=provider, inference_path=inference_path, payload=payload, grant=grant
        )
        safe_query = _sanitize_query_string(query_string)
        self._admit_request(grant, is_token_count=is_token_count)
        url, allowed_hosts = self._resolve_target(provider, inference_path)
        if safe_query:
            url = f"{url}?{safe_query}"
        headers = _build_upstream_headers(provider, grant.secret_plaintext, extra_headers)
        client, stream_cm, resp = await self._open_upstream_stream(
            run_id=grant.run_id,
            token=grant.token,
            url=url,
            allowed_hosts=allowed_hosts,
            body_bytes=body_bytes,
            headers=headers,
            timeout_seconds=timeout_seconds,
        )
        closed = False

        async def _close_once() -> None:
            nonlocal closed
            if closed:
                return
            closed = True
            with self._lock:
                unstarted = self._unstarted_closes.get(grant.run_id)
                if unstarted is not None:
                    unstarted.discard(_close_once)
            await _close_stream_quietly(stream_cm, client)

        with self._lock:
            if self._token_by_run.get(grant.run_id) != grant.token:
                active_now = False
            else:
                active_now = True
                self._unstarted_closes.setdefault(grant.run_id, set()).add(_close_once)
        if not active_now:
            await _close_once()
            raise UnauthorizedError(
                "invalid_llm_proxy_token", "LLM proxy token was revoked before streaming."
            )

        body_iter = self._make_stream_iterator(
            grant=grant,
            resp=resp,
            close_once=_close_once,
            req_model=req_model,
            is_token_count=is_token_count,
            raise_on_stream_error=raise_on_stream_error,
            on_settled=on_settled,
        )
        return StreamedProxyResponse(
            status_code=resp.status_code,
            content_type=resp.headers.get("content-type", "application/json"),
            body_iter=body_iter,
            aclose=_close_once,
        )

    async def forward(
        self,
        *,
        bearer_token: str,
        provider: str,
        inference_path: str,
        body_bytes: bytes,
        extra_headers: Mapping[str, str] | None = None,
        query_string: str = "",
        timeout_seconds: float = 300.0,
    ) -> ProxyResponse:
        """Collect `forward_stream` into a buffered `ProxyResponse` for non-streaming callers."""
        settled_ref: list[tuple[TokenUsage, int | None, CostBasis]] = []
        streamed = await self.forward_stream(
            bearer_token=bearer_token,
            provider=provider,
            inference_path=inference_path,
            body_bytes=body_bytes,
            extra_headers=extra_headers,
            query_string=query_string,
            timeout_seconds=timeout_seconds,
            on_settled=lambda u, c, b: settled_ref.append((u, c, b)),
        )
        chunks = [chunk async for chunk in streamed.body_iter]
        usage, cost_micros, basis = (
            settled_ref[0] if settled_ref else (TokenUsage(), 0, "exact_proxy")
        )
        return ProxyResponse(
            status_code=streamed.status_code,
            content_type=streamed.content_type,
            body_bytes=b"".join(chunks),
            usage=usage,
            cost_micros=cost_micros,
            cost_basis=basis,
        )
