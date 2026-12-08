"""Shared OAuth token envelope helpers and keyed single-flight async refresh coordination."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from sourdough.foundation.contracts.oauth import (
    OAuthTokenEnvelope,
    extract_jwt_claims,
    extract_jwt_exp_ns,
    normalize_secret_key,
    parse_oauth_envelope,
)


def compute_expiry_ns(
    expires_in: object,
    *,
    now_ns: int,
    fallback_token: str | None = None,
) -> int | None:
    """Compute token expiry timestamp in ns from `expires_in` seconds or JWT `exp` claim."""
    if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool) and expires_in > 0:
        return now_ns + int(expires_in * 1_000_000_000)
    if fallback_token:
        return extract_jwt_exp_ns(fallback_token)
    return None


class SingleFlightRefresher:
    """Keyed per-credential async lock and monotonic generation fence for OAuth refreshes."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._generations: dict[str, int] = {}

    def lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def generation(self, key: str) -> int:
        return self._generations.get(key, 0)

    def bump_generation(self, key: str) -> int:
        next_gen = self._generations.get(key, 0) + 1
        self._generations[key] = next_gen
        return next_gen

    async def run[T](self, key: str, fn: Callable[[int], Awaitable[T]]) -> T:
        async with self.lock_for(key):
            return await fn(self.generation(key))


__all__ = [
    "OAuthTokenEnvelope",
    "SingleFlightRefresher",
    "compute_expiry_ns",
    "extract_jwt_claims",
    "extract_jwt_exp_ns",
    "normalize_secret_key",
    "parse_oauth_envelope",
]
