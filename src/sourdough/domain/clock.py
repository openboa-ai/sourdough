"""Deterministic UTC clock protocol and canonical 27-character ISO-8601 formatting."""

from __future__ import annotations

import datetime as dt
import re
from typing import Final, Protocol

UTC_ISO_FORMAT: Final[str] = "%Y-%m-%dT%H:%M:%S.%fZ"
_UTC_ISO_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z\Z")


class Clock(Protocol):
    """Injected time source keeping pure core layers free of wall-clock reads."""

    def now(self) -> dt.datetime:
        """Return the current timezone-aware UTC datetime."""


class SystemClock:
    """Production UTC wall-clock implementation."""

    def now(self) -> dt.datetime:
        """Return current UTC datetime."""
        return dt.datetime.now(dt.UTC)


class FakeClock:
    """Deterministic mutable clock for unit, property, and model-based tests."""

    def __init__(self, initial: dt.datetime | None = None) -> None:
        """Initialize the fake clock to a timezone-aware UTC timestamp."""
        base = initial if initial is not None else dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.UTC)
        self._current = ensure_utc(base)

    def now(self) -> dt.datetime:
        """Return the current simulated UTC timestamp."""
        return self._current

    def set(self, value: dt.datetime) -> None:
        """Set the simulated UTC timestamp."""
        self._current = ensure_utc(value)

    def advance(self, seconds: float) -> dt.datetime:
        """Advance the clock forward by `seconds` and return the new UTC timestamp."""
        self._current = self._current + dt.timedelta(seconds=seconds)
        return self._current


def ensure_utc(value: dt.datetime) -> dt.datetime:
    """Validate timezone awareness and normalize `value` to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Naive datetime rejected; timezone-aware UTC datetime is required.")
    return value.astimezone(dt.UTC)


def format_utc(value: dt.datetime) -> str:
    """Format a timezone-aware datetime into canonical 27-char UTC ISO-8601."""
    return ensure_utc(value).strftime(UTC_ISO_FORMAT)


def parse_utc(raw: str) -> dt.datetime:
    """Parse an ISO-8601 UTC timestamp into a timezone-aware UTC datetime."""
    if _UTC_ISO_RE.fullmatch(raw) is not None:
        return dt.datetime.strptime(raw, UTC_ISO_FORMAT).replace(tzinfo=dt.UTC)
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    parsed = dt.datetime.fromisoformat(normalized)
    return ensure_utc(parsed)


def utc_day_key(value: dt.datetime) -> str:
    """Return canonical `YYYY-MM-DD` UTC day bucket."""
    return ensure_utc(value).strftime("%Y-%m-%d")


def utc_month_key(value: dt.datetime) -> str:
    """Return canonical `YYYY-MM` UTC month bucket."""
    return ensure_utc(value).strftime("%Y-%m")


def utc_hour_key(value: dt.datetime) -> str:
    """Return canonical `YYYY-MM-DDTHH` UTC hour bucket."""
    return ensure_utc(value).strftime("%Y-%m-%dT%H")


def utc_window_key(value: dt.datetime, window_seconds: int) -> str:
    """Return deterministic epoch-aligned window bucket key for `window_seconds`."""
    if window_seconds <= 0:
        raise ValueError("window_seconds must be positive.")
    epoch_sec = int(ensure_utc(value).timestamp())
    bucket_start = (epoch_sec // window_seconds) * window_seconds
    return f"w{window_seconds}:{bucket_start}"
