"""Zero-secret `LlmBudgetProxy` with inference allowlisting, `0ms` revocation, and metering."""

from __future__ import annotations

import asyncio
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
    from collections.abc import Callable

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
    r"^v1beta/models/([A-Za-z0-9._-]+):(?:generateContent|streamGenerateContent)\Z"
)
_ALLOWED_INFERENCE_PATHS: Final[MappingProxyType[str, frozenset[str]]] = MappingProxyType(
    {
        "openai": frozenset({"v1/responses", "v1/chat/completions"}),
        "anthropic": frozenset({"v1/messages"}),
    }
)
_DEFAULT_MAX_OUTPUT_TOKENS: Final[int] = 4096
_ONE_MILLION: Final[int] = 1_000_000


@dataclass(frozen=True, slots=True)
class RegisteredProxyGrant:
    """Ephemeral per-`Run` LLM proxy token bound to exact provider, model, and budget ceiling."""

    token: str
    run_id: str
    work_id: str
    agent_id: str
    provider: str
    model: str
    secret_plaintext: str
    budget_remaining_micros: int
    shared_scopes: tuple[tuple[str, int, int], ...] = ()  # (scope_key, cap_micros, db_settled)


@dataclass(frozen=True, slots=True)
class ProxyResponse:
    """Metered upstream inference response returned over the Worker Plane listener."""

    status_code: int
    content_type: str
    body_bytes: bytes
    usage: TokenUsage
    cost_micros: int | None
    cost_basis: CostBasis


def _is_inference_path_allowed(provider: str, path: str) -> bool:
    clean = path.lstrip("/")
    if provider == "google":
        return _GOOGLE_PATH_RE.fullmatch(clean) is not None
    allowed = _ALLOWED_INFERENCE_PATHS.get(provider)
    return allowed is not None and clean in allowed


def _inject_provider_auth(provider: str, secret: str) -> dict[str, str]:
    if provider == "openai":
        return {"Authorization": f"Bearer {secret}"}
    if provider == "anthropic":
        return {"x-api-key": secret, "anthropic-version": "2023-06-01"}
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


def _assert_pinned_model(
    *,
    provider: str,
    inference_path: str,
    payload: dict[str, object],
    pinned_model: str,
) -> None:
    clean = inference_path.lstrip("/")
    if provider == "google":
        match = _GOOGLE_PATH_RE.fullmatch(clean)
        req_model = match.group(1) if match else ""
        if req_model != pinned_model:
            raise ForbiddenError(
                "proxy_model_mismatch",
                f"Proxy pinned to model {pinned_model!r}, got {req_model!r}.",
            )
        return
    req_model = payload.get("model")
    if not isinstance(req_model, str) or req_model != pinned_model:
        raise ForbiddenError(
            "proxy_model_mismatch",
            f"Proxy pinned to model {pinned_model!r}, got {req_model!r}.",
        )


def _extract_requested_output_tokens(
    provider: str, inference_path: str, payload: dict[str, object]
) -> tuple[str, int, int]:
    """Return `(limit_field, requested_output_tokens, choice_multiplier)` for provider request."""
    clean = inference_path.lstrip("/")
    if provider == "google":
        gen_cfg = payload.get("generationConfig")
        raw_cap = gen_cfg.get("maxOutputTokens") if isinstance(gen_cfg, dict) else None
        raw_n = gen_cfg.get("candidateCount") if isinstance(gen_cfg, dict) else 1
        limit_field = "generationConfig.maxOutputTokens"
    elif provider == "anthropic":
        raw_cap = payload.get("max_tokens")
        raw_n = 1
        limit_field = "max_tokens"
    elif clean == "v1/responses":
        raw_cap = payload.get("max_output_tokens")
        raw_n = 1
        limit_field = "max_output_tokens"
    else:
        limit_field = (
            "max_completion_tokens" if "max_completion_tokens" in payload else "max_tokens"
        )
        raw_cap = payload.get(limit_field)
        raw_n = payload.get("n", 1)

    if raw_cap is None:
        req_out = _DEFAULT_MAX_OUTPUT_TOKENS
    elif isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap > 0:
        req_out = raw_cap
    else:
        raise ValidationError(
            "invalid_max_tokens",
            f"Output token limit {limit_field!r} must be a positive integer.",
        )
    if isinstance(raw_n, int) and not isinstance(raw_n, bool) and raw_n >= 1:
        mult = raw_n
    else:
        raise ValidationError("invalid_choice_count", "Choice multiplier must be a positive int.")
    return limit_field, req_out, mult


def _apply_output_cap(
    payload: dict[str, object], *, provider: str, limit_field: str, max_out: int
) -> bytes:
    clamped = dict(payload)
    if provider == "google":
        gen_cfg = clamped.get("generationConfig")
        updated_cfg = dict(gen_cfg) if isinstance(gen_cfg, dict) else {}
        updated_cfg["maxOutputTokens"] = max_out
        clamped["generationConfig"] = updated_cfg
    else:
        clamped[limit_field] = max_out
        if limit_field == "max_completion_tokens":
            clamped.pop("max_tokens", None)
    return json.dumps(clamped, separators=(",", ":")).encode("utf-8")


def _merge_usage(a: TokenUsage, b: TokenUsage) -> TokenUsage:
    return TokenUsage(
        input_tokens=max(a.input_tokens, b.input_tokens),
        cached_input_tokens=max(a.cached_input_tokens, b.cached_input_tokens),
        output_tokens=max(a.output_tokens, b.output_tokens),
    )


def _extract_usage_from_json(payload: object) -> TokenUsage:
    if isinstance(payload, list):
        merged = TokenUsage()
        for item in payload:
            merged = _merge_usage(merged, _extract_usage_from_json(item))
        return merged
    if not isinstance(payload, dict):
        return TokenUsage()
    merged = TokenUsage()
    for nested_key in ("response", "message"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            merged = _merge_usage(merged, _extract_usage_from_json(nested))
    usage = payload.get("usage") or payload.get("usageMetadata")
    if not isinstance(usage, dict):
        return merged
    inp = int(
        usage.get("input_tokens")
        or usage.get("prompt_tokens")
        or usage.get("promptTokenCount")
        or 0
    )
    out = int(
        usage.get("output_tokens")
        or usage.get("completion_tokens")
        or usage.get("candidatesTokenCount")
        or 0
    )
    cached = int(usage.get("cache_read_input_tokens") or usage.get("cachedContentTokenCount") or 0)
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
    if isinstance(details, dict) and cached == 0:
        cached = int(details.get("cached_tokens") or 0)
    direct = TokenUsage(
        input_tokens=max(0, inp),
        cached_input_tokens=max(0, cached),
        output_tokens=max(0, out),
    )
    return _merge_usage(merged, direct)


def _extract_usage_from_response(body_bytes: bytes) -> tuple[TokenUsage, bool]:
    text = body_bytes.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        pass
    else:
        usage = _extract_usage_from_json(parsed)
        has_usage = (
            usage.input_tokens > 0 or usage.output_tokens > 0 or usage.cached_input_tokens > 0
        )
        return usage, has_usage
    merged = TokenUsage()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if not data_str or data_str == "[DONE]":
            continue
        try:
            frame = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        merged = _merge_usage(merged, _extract_usage_from_json(frame))
    has_usage = (
        merged.input_tokens > 0 or merged.output_tokens > 0 or merged.cached_input_tokens > 0
    )
    return merged, has_usage


class LlmBudgetProxy:
    """In-process LLM proxy enforcing zero-secret workers, `0ms` revocation, and budget caps."""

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
        self._reserved_by_run: dict[str, int] = {}
        self._unpriced_by_run: dict[str, bool] = {}
        self._usage_by_run: dict[str, TokenUsage] = {}
        self._inflight_tasks: dict[str, set[asyncio.Task[object]]] = {}
        # Shared live budget scopes across concurrently executing unsettled runs:
        self._run_scopes: dict[str, tuple[str, ...]] = {}
        self._scope_cap: dict[str, int] = {}
        self._scope_db_settled: dict[str, int] = {}
        self._scope_live_spent: dict[str, int] = {}
        self._scope_live_reserved: dict[str, int] = {}

    def register_run(self, grant: RegisteredProxyGrant) -> None:
        """Register an active ephemeral LLM proxy grant for one `Run`."""
        with self._lock:
            self._grants_by_token[grant.token] = grant
            self._token_by_run[grant.run_id] = grant.token
            self._spent_by_run[grant.run_id] = 0
            self._reserved_by_run[grant.run_id] = 0
            self._unpriced_by_run[grant.run_id] = False
            self._usage_by_run[grant.run_id] = TokenUsage()
            scope_keys: list[str] = []
            for scope_key, cap_micros, db_settled in grant.shared_scopes:
                scope_keys.append(scope_key)
                self._scope_cap[scope_key] = cap_micros
                self._scope_db_settled[scope_key] = max(
                    self._scope_db_settled.get(scope_key, 0), db_settled
                )
            self._run_scopes[grant.run_id] = tuple(scope_keys)

    def unsettled_scope_committed(self, scope_key: str) -> int:
        """Return live unsettled spent + reserved micros across active runs on `scope_key`."""
        with self._lock:
            return self._scope_live_spent.get(scope_key, 0) + self._scope_live_reserved.get(
                scope_key, 0
            )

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
        """Revoke one run's token and cancel any in-flight upstream requests in `0ms`."""
        with self._lock:
            token = self._token_by_run.pop(run_id, None)
            if token is not None:
                self._grants_by_token.pop(token, None)
            tasks = tuple(self._inflight_tasks.pop(run_id, ()))
        for task in tasks:
            task.cancel()

    def revoke_all(self) -> None:
        """Revoke every active LLM proxy token and sever all streams in `0ms` (`Company Pause`)."""
        with self._lock:
            self._grants_by_token.clear()
            self._token_by_run.clear()
            tasks = [t for group in self._inflight_tasks.values() for t in group]
            self._inflight_tasks.clear()
        for task in tasks:
            task.cancel()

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

    def _reserve_budget_and_clamp_body(
        self,
        grant: RegisteredProxyGrant,
        *,
        provider: str,
        inference_path: str,
        payload: dict[str, object],
        raw_body: bytes,
    ) -> tuple[int, bytes]:
        limit_field, req_out, mult = _extract_requested_output_tokens(
            provider, inference_path, payload
        )
        est_in = max(1, (len(raw_body) + 1) // 2)
        in_cost, _ = calculate_cost_micros(
            model=grant.model,
            provider=provider,
            usage=TokenUsage(input_tokens=est_in),
            exact_source=True,
        )
        out_1m_cost, _ = calculate_cost_micros(
            model=grant.model,
            provider=provider,
            usage=TokenUsage(output_tokens=_ONE_MILLION),
            exact_source=True,
        )
        with self._lock:
            spent = self._spent_by_run.get(grant.run_id, 0)
            reserved = self._reserved_by_run.get(grant.run_id, 0)
            available = grant.budget_remaining_micros - spent - reserved
            active_scopes = self._run_scopes.get(grant.run_id, ())
            for scope_key in active_scopes:
                s_cap = self._scope_cap.get(scope_key, 0)
                s_used = (
                    self._scope_db_settled.get(scope_key, 0)
                    + self._scope_live_spent.get(scope_key, 0)
                    + self._scope_live_reserved.get(scope_key, 0)
                )
                available = min(available, s_cap - s_used)
            if grant.budget_remaining_micros <= 0 or available <= 0:
                raise BudgetExceededError("run_budget_exhausted", "Run LLM budget ceiling reached.")
            if in_cost is None or out_1m_cost is None:
                # Unknown pricing: serialize by reserving full remaining budget until settled.
                self._reserved_by_run[grant.run_id] = reserved + available
                for scope_key in active_scopes:
                    self._scope_live_reserved[scope_key] = (
                        self._scope_live_reserved.get(scope_key, 0) + available
                    )
                return available, raw_body
            input_floor = max(1, in_cost)
            if input_floor > available:
                raise BudgetExceededError(
                    "run_budget_exhausted",
                    "Estimated request input cost exceeds remaining run LLM budget.",
                )
            rem_for_out = available - input_floor
            if out_1m_cost > 0:
                max_affordable_total_out = (rem_for_out * _ONE_MILLION) // out_1m_cost
                max_affordable_per_choice = max_affordable_total_out // mult
                if max_affordable_per_choice < 1:
                    raise BudgetExceededError(
                        "run_budget_exhausted",
                        "Remaining run LLM budget cannot cover minimum response output.",
                    )
                effective_out = min(req_out, max_affordable_per_choice)
                out_worst = (
                    effective_out * mult * out_1m_cost + (_ONE_MILLION - 1)
                ) // _ONE_MILLION
                reserve_micros = min(available, input_floor + out_worst)
            else:
                effective_out = req_out
                reserve_micros = min(available, input_floor)
            self._reserved_by_run[grant.run_id] = reserved + reserve_micros
            for scope_key in active_scopes:
                self._scope_live_reserved[scope_key] = (
                    self._scope_live_reserved.get(scope_key, 0) + reserve_micros
                )
        forwarded = _apply_output_cap(
            payload, provider=provider, limit_field=limit_field, max_out=effective_out
        )
        return reserve_micros, forwarded

    def _release_reserved(self, run_id: str, reserve_micros: int) -> None:
        if reserve_micros <= 0:
            return
        with self._lock:
            cur = self._reserved_by_run.get(run_id, 0)
            self._reserved_by_run[run_id] = max(0, cur - reserve_micros)
            for scope_key in self._run_scopes.get(run_id, ()):
                self._scope_live_reserved[scope_key] = max(
                    0, self._scope_live_reserved.get(scope_key, 0) - reserve_micros
                )

    def _record_usage(
        self,
        grant: RegisteredProxyGrant,
        body_bytes: bytes,
        *,
        status_code: int,
        release_reserved_micros: int = 0,
    ) -> tuple[TokenUsage, int | None, CostBasis]:
        usage, has_usage = _extract_usage_from_response(body_bytes)
        if not has_usage and 200 <= status_code < 300:
            cost_micros: int | None = None
            basis: CostBasis = "unpriced_tokens"
        else:
            cost_micros, basis = calculate_cost_micros(
                model=grant.model, provider=grant.provider, usage=usage, exact_source=True
            )
        with self._lock:
            active_scopes = self._run_scopes.get(grant.run_id, ())
            if release_reserved_micros > 0:
                cur_res = self._reserved_by_run.get(grant.run_id, 0)
                self._reserved_by_run[grant.run_id] = max(0, cur_res - release_reserved_micros)
                for scope_key in active_scopes:
                    self._scope_live_reserved[scope_key] = max(
                        0, self._scope_live_reserved.get(scope_key, 0) - release_reserved_micros
                    )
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
                for scope_key in active_scopes:
                    self._scope_live_spent[scope_key] = (
                        self._scope_live_spent.get(scope_key, 0) + cost_micros
                    )
            else:
                self._unpriced_by_run[grant.run_id] = True
        if self._on_usage is not None:
            self._on_usage(grant.run_id, usage, cost_micros, basis)
        return usage, cost_micros, basis

    async def forward(
        self,
        *,
        bearer_token: str,
        provider: str,
        inference_path: str,
        body_bytes: bytes,
        timeout_seconds: float = 120.0,
    ) -> ProxyResponse:
        """Validate grant, pin endpoint & model, reserve worst-case budget, and meter exact cost."""
        grant = self._authenticate(bearer_token, provider)
        if not _is_inference_path_allowed(provider, inference_path):
            raise ForbiddenError(
                "inference_path_forbidden",
                f"Path {inference_path!r} is not an allowlisted inference endpoint.",
            )
        payload = _parse_json_request(body_bytes)
        _assert_pinned_model(
            provider=provider,
            inference_path=inference_path,
            payload=payload,
            pinned_model=grant.model,
        )
        base = self._overrides.get(provider) or PROVIDER_BASE_URLS.get(provider)
        if not base:
            raise ForbiddenError("unsupported_llm_provider", f"Unknown provider: {provider!r}")
        url = f"{base.rstrip('/')}/{inference_path.lstrip('/')}"
        if provider in self._overrides:
            override_host = (urllib.parse.urlsplit(base).hostname or "").strip().lower()
            allowed_hosts: tuple[str, ...] = (override_host,) if override_host else ()
        else:
            allowed_hosts = PROVIDER_ALLOWED_HOSTS[provider]
        headers = {
            "Content-Type": "application/json",
            **_inject_provider_auth(provider, grant.secret_plaintext),
        }

        reserve_micros, clamped_body = self._reserve_budget_and_clamp_body(
            grant,
            provider=provider,
            inference_path=inference_path,
            payload=payload,
            raw_body=body_bytes,
        )
        reservation_released = False
        current_task = asyncio.current_task()
        if current_task is not None:
            with self._lock:
                self._inflight_tasks.setdefault(grant.run_id, set()).add(current_task)
        try:
            async with build_pinned_async_client(
                allowed_hosts=allowed_hosts,
                policy=self._ssrf_policy,
                timeout_seconds=timeout_seconds,
            ) as client:
                resp = await client.post(url, content=clamped_body, headers=headers)
            usage, cost_micros, basis = self._record_usage(
                grant,
                resp.content,
                status_code=resp.status_code,
                release_reserved_micros=reserve_micros,
            )
            reservation_released = True
        except httpx.HTTPError as exc:
            raise ExternalGatewayError(
                "llm_upstream_error",
                self._scrubber.scrub_text(f"LLM upstream failure: {exc}"),
            ) from exc
        finally:
            if not reservation_released:
                self._release_reserved(grant.run_id, reserve_micros)
            if current_task is not None:
                with self._lock:
                    group = self._inflight_tasks.get(grant.run_id)
                    if group is not None:
                        group.discard(current_task)

        return ProxyResponse(
            status_code=resp.status_code,
            content_type=resp.headers.get("content-type", "application/json"),
            body_bytes=resp.content,
            usage=usage,
            cost_micros=cost_micros,
            cost_basis=basis,
        )
