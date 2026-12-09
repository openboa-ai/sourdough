"""Plane 1 single-flight LLM OAuth credential manager, SecretStore write-back & circuit breaker."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import TypedDict, Unpack

import httpx

from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import LlmAuthAlert, RefreshedLlmCredential
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import SourdoughError, UnauthorizedError
from sourdough.foundation.oauth import SingleFlightRefresher, normalize_secret_key
from sourdough.foundation.telemetry import get_logger
from sourdough.runtime.proxy.llm_codec import ProviderEndpoint
from sourdough.runtime.proxy.llm_refreshers import (
    DEFAULT_CODEX_CLIENT_ID,
    DEFAULT_CODEX_REFRESH_URL,
    LlmOAuthRefresher,
    LlmOAuthRefreshError,
    OpenAICodexOAuthRefresher,
    StandardOAuth2LlmRefresher,
    extract_oauth_expiry_ns,
)

DEFAULT_PROACTIVE_SKEW_NS = 300 * 1_000_000_000
_log = get_logger("sourdough.llm.auth")


class CallbackOAuthRefresher:
    """Adapter bridging a simple `async (provider) -> secret` callback to LlmOAuthRefresher."""

    def __init__(self, fn: Callable[[str], Awaitable[str]]) -> None:
        self._fn = fn

    def supports(self, endpoint: ProviderEndpoint, raw_secret: str) -> bool:
        _ = (endpoint, raw_secret)
        return True

    async def refresh(
        self,
        endpoint: ProviderEndpoint,
        raw_secret: str,
        *,
        now_ns: int,
        client: httpx.AsyncClient,
        secret_store: SecretStore,
    ) -> RefreshedLlmCredential:
        _ = (raw_secret, now_ns, client, secret_store)
        return RefreshedLlmCredential(raw_secret=await self._fn(endpoint.provider))


class LlmCredentialManagerOptions(TypedDict, total=False):
    """Optional dependency and timing overrides for LlmCredentialManager."""

    refreshers: Sequence[LlmOAuthRefresher] | None
    http_client: httpx.AsyncClient | None
    transport: EventTransport | None
    clock: Clock | None
    proactive_skew_ns: int


class LlmCredentialManager:
    """Single-flight Plane 1 LLM OAuth credential cache, refresh CAS, persistence & breaker."""

    def __init__(
        self,
        secret_store: SecretStore,
        **kwargs: Unpack[LlmCredentialManagerOptions],
    ) -> None:
        refreshers = kwargs.get("refreshers")
        http_client = kwargs.get("http_client")
        transport = kwargs.get("transport")
        clock = kwargs.get("clock")
        proactive_skew_ns = kwargs.get("proactive_skew_ns", DEFAULT_PROACTIVE_SKEW_NS)
        self._secrets = secret_store
        self._refreshers: tuple[LlmOAuthRefresher, ...] = (
            tuple(refreshers)
            if refreshers is not None
            else (OpenAICodexOAuthRefresher(), StandardOAuth2LlmRefresher())
        )
        self._http = http_client
        self._transport = transport
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = UuidIdGenerator()
        self._proactive_skew_ns = max(0, proactive_skew_ns)
        self._flight = SingleFlightRefresher()
        self._cache: dict[str, str] = {}
        self._broken: dict[str, LlmAuthAlert] = {}

    def invalidate(self, key_or_ref: str) -> None:
        """Clear cached token, clear breaker, and bump generation to fence in-flight refreshes."""
        key = normalize_secret_key(key_or_ref)
        self._flight.bump_generation(key)
        self._cache.pop(key, None)
        self._broken.pop(key, None)

    def active_alerts(self) -> tuple[LlmAuthAlert, ...]:
        """Return currently tripped permanent LLM auth alerts."""
        return tuple(self._broken.values())

    def _find_refresher(self, endpoint: ProviderEndpoint, raw: str) -> LlmOAuthRefresher | None:
        for ref in self._refreshers:
            if ref.supports(endpoint, raw):
                return ref
        return None

    def _skew_ns(self, endpoint: ProviderEndpoint) -> int:
        if endpoint.oauth is not None:
            return endpoint.oauth.proactive_skew_seconds * 1_000_000_000
        return self._proactive_skew_ns

    def _needs_proactive(self, endpoint: ProviderEndpoint, raw: str, now_ns: int) -> bool:
        if self._find_refresher(endpoint, raw) is None:
            return False
        exp_ns = extract_oauth_expiry_ns(raw)
        return exp_ns is not None and (exp_ns - now_ns) <= self._skew_ns(endpoint)

    async def resolve_credential(self, endpoint: ProviderEndpoint) -> str:
        """Resolve current secret, performing resilient proactive refresh when near expiry."""
        key = normalize_secret_key(endpoint.secret_ref)
        if alert := self._broken.get(key):
            raise UnauthorizedError(
                f"LLM OAuth credential '{key}' requires Board re-login ({alert.reason_code}).",
                hint=f"Rotate credential via PUT /v1/admin/secrets/{key}.",
            )
        raw = self._cache.get(key) or self._secrets.resolve_secret(endpoint.secret_ref).reveal()
        now_ns = self._clock.now_ns()
        if self._needs_proactive(endpoint, raw, now_ns):
            exp_ns = extract_oauth_expiry_ns(raw)
            try:
                refreshed = await self._locked_refresh(endpoint, failed_secret=None, proactive=True)
                if refreshed is not None:
                    return refreshed
            except (LlmOAuthRefreshError, httpx.HTTPError) as exc:
                if exp_ns is not None and exp_ns > now_ns:
                    _log.warning("llm_oauth_proactive_fallback", secret_key=key, error=str(exc))
                    return raw
                raise
        return raw

    async def refresh_after_401(
        self, endpoint: ProviderEndpoint, *, failed_secret: str
    ) -> str | None:
        """Stampede-proof single-flight refresh triggered by an upstream HTTP 401."""
        try:
            return await self._locked_refresh(
                endpoint, failed_secret=failed_secret, proactive=False
            )
        except (LlmOAuthRefreshError, httpx.HTTPError) as exc:
            _log.warning(
                "llm_oauth_401_refresh_transient_failed",
                secret_key=normalize_secret_key(endpoint.secret_ref),
                error=str(exc),
            )
            return None

    async def _locked_refresh(
        self, endpoint: ProviderEndpoint, *, failed_secret: str | None, proactive: bool
    ) -> str | None:
        key = normalize_secret_key(endpoint.secret_ref)
        async with self._flight.lock_for(key):
            if alert := self._broken.get(key):
                raise UnauthorizedError(
                    f"LLM OAuth credential '{key}' requires Board re-login ({alert.reason_code})."
                )
            cached = self._cache.get(key)
            if failed_secret is not None and cached is not None and cached != failed_secret:
                return cached
            stored = self._secrets.resolve_secret(endpoint.secret_ref).reveal()
            if failed_secret is not None and stored != failed_secret:
                self._cache[key] = stored
                return stored
            current = cached or stored
            now_ns = self._clock.now_ns()
            if proactive and not self._needs_proactive(endpoint, current, now_ns):
                return current
            refresher = self._find_refresher(endpoint, current)
            if refresher is None:
                return current if proactive else None
            return await self._execute_locked_refresh(endpoint, key, refresher, current, now_ns)

    async def _execute_locked_refresh(
        self,
        endpoint: ProviderEndpoint,
        key: str,
        refresher: LlmOAuthRefresher,
        current: str,
        now_ns: int,
    ) -> str:
        gen_before = self._flight.generation(key)
        try:
            refreshed = await self._invoke_refresher(refresher, endpoint, current, now_ns)
        except LlmOAuthRefreshError as exc:
            if self._flight.generation(key) != gen_before:
                return self._secrets.resolve_secret(endpoint.secret_ref).reveal()
            if exc.permanent:
                await self._trip_breaker(key, endpoint.provider, exc, now_ns)
                msg = f"LLM OAuth credential '{key}' requires Board re-login ({exc.reason_code})."
                raise UnauthorizedError(
                    msg,
                    hint=f"Rotate credential via PUT /v1/admin/secrets/{key}.",
                ) from exc
            raise
        if self._flight.generation(key) != gen_before:
            _log.info("llm_oauth_refresh_discarded_stale_generation", secret_key=key)
            return self._secrets.resolve_secret(endpoint.secret_ref).reveal()
        self._cache[key] = refreshed.raw_secret
        self._persist(key, refreshed.raw_secret)
        return refreshed.raw_secret

    async def _invoke_refresher(
        self, refresher: LlmOAuthRefresher, endpoint: ProviderEndpoint, current: str, now_ns: int
    ) -> RefreshedLlmCredential:
        if self._http is not None:
            return await refresher.refresh(
                endpoint, current, now_ns=now_ns, client=self._http, secret_store=self._secrets
            )
        async with httpx.AsyncClient(timeout=20.0) as client:
            return await refresher.refresh(
                endpoint, current, now_ns=now_ns, client=client, secret_store=self._secrets
            )

    def _persist(self, key: str, raw_secret: str) -> None:
        if self._secrets.store_name == "env":
            _log.warning("llm_oauth_persist_ephemeral", secret_key=key)
        try:
            self._secrets.put_secret(key, raw_secret)
        except SourdoughError as exc:
            _log.warning("llm_oauth_persist_failed", secret_key=key, error=str(exc))

    async def _trip_breaker(
        self, key: str, provider: str, exc: LlmOAuthRefreshError, now_ns: int
    ) -> None:
        self._cache.pop(key, None)
        alert = LlmAuthAlert(
            secret_key=key,
            provider=provider,
            reason_code=exc.reason_code,
            message=exc.message,
            occurred_at_ns=now_ns,
        )
        already = key in self._broken
        self._broken[key] = alert
        if already or self._transport is None:
            return
        try:
            await self._transport.publish(
                EventEnvelope(
                    event_id=self._ids.new_id("ev"),
                    topic="company.health_alert",
                    source="runtime.llm_auth",
                    actor_id="system",
                    resource_ref=f"secret:{key}",
                    dedupe_key=f"llm-auth-relogin:{key}:{exc.reason_code}",
                    occurred_at_ns=now_ns,
                    payload={
                        "kind": "llm_auth_relogin_required",
                        "secret_key": key,
                        "provider": provider,
                        "reason_code": exc.reason_code,
                        "message": exc.message,
                    },
                )
            )
        except (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError) as pub_exc:
            _log.warning("llm_auth_alert_publish_failed", secret_key=key, error=str(pub_exc))


__all__ = [
    "DEFAULT_CODEX_CLIENT_ID",
    "DEFAULT_CODEX_REFRESH_URL",
    "DEFAULT_PROACTIVE_SKEW_NS",
    "LlmCredentialManager",
    "LlmOAuthRefreshError",
    "LlmOAuthRefresher",
    "OpenAICodexOAuthRefresher",
    "StandardOAuth2LlmRefresher",
]
