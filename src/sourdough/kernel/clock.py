"""Injected Clock protocol and fixed-width 27-char canonical UTC timestamp codec."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol

CANONICAL_TS_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z\Z"
)
_RFC3339_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})\Z"
)


def _require_aware_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Naive datetime rejected; timezone-aware UTC datetime is required.")
    return dt.astimezone(UTC)


class Clock(Protocol):
    """Injected deterministic time source used across all domain and security logic."""

    def now_utc(self) -> datetime:
        """Return current timezone-aware UTC datetime."""

    def monotonic(self) -> float:
        """Return monotonic seconds for elapsed duration measurements."""


class SystemClock:
    """Production wall-clock and monotonic clock implementation."""

    def now_utc(self) -> datetime:
        """Return current UTC datetime."""
        return datetime.now(tz=UTC)

    def monotonic(self) -> float:
        """Return current monotonic seconds."""
        return time.monotonic()


class FixedClock:
    """Mutable deterministic clock for unit, contract, and longevity tests."""

    def __init__(self, initial: datetime | None = None, *, monotonic_start: float = 0.0) -> None:
        """Initialize fixed clock at an explicit UTC instant."""
        base = initial if initial is not None else datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        self._now = _require_aware_utc(base)
        self._mono = monotonic_start

    def now_utc(self) -> datetime:
        """Return current deterministic UTC instant."""
        return self._now

    def monotonic(self) -> float:
        """Return deterministic monotonic seconds."""
        return self._mono

    def advance(self, delta: timedelta) -> datetime:
        """Advance UTC wall clock and monotonic clock forward by non-negative `delta`."""
        if delta < timedelta(0):
            raise ValueError("FixedClock.advance requires a non-negative timedelta.")
        self._now = self._now + delta
        self._mono += delta.total_seconds()
        return self._now

    def set(self, target: datetime) -> None:
        """Set wall clock explicitly to a timezone-aware UTC instant without reversing monotonic."""
        new_utc = _require_aware_utc(target)
        delta_s = (new_utc - self._now).total_seconds()
        self._now = new_utc
        if delta_s > 0:
            self._mono += delta_s


def format_utc(dt: datetime) -> str:
    """Format a timezone-aware datetime into fixed-width 27-char UTC RFC 3339."""
    utc = _require_aware_utc(dt)
    return (
        f"{utc.year:04d}-{utc.month:02d}-{utc.day:02d}"
        f"T{utc.hour:02d}:{utc.minute:02d}:{utc.second:02d}.{utc.microsecond:06d}Z"
    )


def now_utc_str(clock: Clock) -> str:
    """Return canonical 27-char UTC timestamp string from `clock`."""
    return format_utc(clock.now_utc())


def parse_utc(raw: str) -> datetime:
    """Parse a strict ASCII RFC 3339 timestamp string into a timezone-aware UTC datetime."""
    if not raw or _RFC3339_RE.fullmatch(raw) is None:
        raise ValueError(f"Timestamp {raw!r} is not valid RFC 3339 with timezone offset.")
    normalized = f"{raw[:-1]}+00:00" if raw[-1] in {"Z", "z"} else raw
    return _require_aware_utc(datetime.fromisoformat(normalized))


def is_canonical_utc_str(raw: str) -> bool:
    """Return True when `raw` is a valid 27-char canonical UTC timestamp."""
    if len(raw) != 27 or CANONICAL_TS_RE.fullmatch(raw) is None:
        return False
    try:
        parse_utc(raw)
    except ValueError:
        return False
    return True


def utc_day_key(dt: datetime) -> str:
    """Return canonical UTC `YYYY-MM-DD` daily budget window key."""
    return _require_aware_utc(dt).strftime("%Y-%m-%d")


def utc_month_key(dt: datetime) -> str:
    """Return canonical UTC `YYYY-MM` monthly budget window key."""
    return _require_aware_utc(dt).strftime("%Y-%m")
