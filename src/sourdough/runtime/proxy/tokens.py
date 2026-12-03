"""In-memory 256-bit ShiftTokenRegistry storing strictly SHA-256 digests (REQ-GW-03)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading

from sourdough.foundation.contracts.proxy import ShiftPrincipal
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import UnauthorizedError


def _digest(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


class ShiftTokenRegistry:
    """Thread-safe in-memory registry for short-lived scoped Bearer ShiftTokens."""

    def __init__(self, *, clock: Clock | None = None) -> None:
        self._clock: Clock = clock or SystemClock()
        self._lock = threading.Lock()
        self._by_digest: dict[str, ShiftPrincipal] = {}
        self._digest_by_shift: dict[str, str] = {}

    def mint(self, principal: ShiftPrincipal) -> str:
        """Mint a 256-bit CSPRNG token and persist ONLY its SHA-256 digest in memory."""
        raw = secrets.token_urlsafe(32)
        dig = _digest(raw)
        with self._lock:
            old = self._digest_by_shift.pop(principal.shift_id, None)
            if old is not None:
                self._by_digest.pop(old, None)
            self._by_digest[dig] = principal
            self._digest_by_shift[principal.shift_id] = dig
        return raw

    def verify(self, raw_token: str) -> ShiftPrincipal:
        """Verify token via constant-time digest comparison and enforce expiration."""
        if not raw_token:
            raise UnauthorizedError("Missing Bearer ShiftToken.")
        candidate = _digest(raw_token)
        now_ns = self._clock.now_ns()
        with self._lock:
            matched: ShiftPrincipal | None = None
            matched_dig: str | None = None
            for stored_dig, principal in self._by_digest.items():
                if hmac.compare_digest(stored_dig, candidate):
                    matched = principal
                    matched_dig = stored_dig
                    break
            if matched is None:
                raise UnauthorizedError(
                    "Invalid or revoked ShiftToken.",
                    hint="Shift may have completed, paused, or been fenced.",
                )
            if now_ns >= matched.expires_at_ns:
                if matched_dig is not None:
                    self._by_digest.pop(matched_dig, None)
                self._digest_by_shift.pop(matched.shift_id, None)
                raise UnauthorizedError("ShiftToken expired.")
            return matched

    def revoke_shift(self, shift_id: str) -> bool:
        """Synchronously revoke the token bound to one shift_id (0ms)."""
        with self._lock:
            dig = self._digest_by_shift.pop(shift_id, None)
            if dig is None:
                return False
            self._by_digest.pop(dig, None)
            return True

    def revoke_agent(self, agent_id: str) -> int:
        """Synchronously revoke all active tokens belonging to one agent_id."""
        with self._lock:
            to_drop = [d for d, p in self._by_digest.items() if p.agent_id == agent_id]
            for dig in to_drop:
                principal = self._by_digest.pop(dig)
                self._digest_by_shift.pop(principal.shift_id, None)
            return len(to_drop)

    def revoke_all(self) -> int:
        """Synchronously revoke 100% of active tokens (Emergency Pause / Kill Switch)."""
        with self._lock:
            count = len(self._by_digest)
            self._by_digest.clear()
            self._digest_by_shift.clear()
            return count

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._by_digest)
