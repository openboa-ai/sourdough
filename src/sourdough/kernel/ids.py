"""Canonical prefixed RFC 9562 UUIDv7 identifiers and slug validators."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal, Protocol

from sourdough.kernel.clock import SystemClock

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.kernel.clock import Clock

EntityKind = Literal[
    "company",
    "agent",
    "task",
    "trigger",
    "session",
    "proposal",
    "external_action",
    "finding",
    "connector",
    "secret",
    "audit",
]

ENTITY_PREFIXES: Final[Mapping[EntityKind, str]] = MappingProxyType(
    {
        "company": "cmp",
        "agent": "agt",
        "task": "tsk",
        "trigger": "trg",
        "session": "ses",
        "proposal": "prp",
        "external_action": "act",
        "finding": "fnd",
        "connector": "con",
        "secret": "sec",
        "audit": "aud",
    }
)

SLUG_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\Z")
_UUID_HEX_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z"
)
_MAX_UUID7_MS: Final[int] = (1 << 48) - 1
_STDLIB_UUID7_LOCK: Final[threading.Lock] = threading.Lock()


def _encode_uuidv7(ms: int, seq: int) -> str:
    rand_b = int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1)
    value = (ms << 80) | (0x7 << 76) | (seq << 64) | (0x2 << 62) | rand_b
    raw = f"{value:032x}"
    return f"{raw[0:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:32]}"


class IdGenerator(Protocol):
    """Injected canonical identifier generator owned by service instances."""

    def new_id(self, kind: EntityKind) -> str:
        """Return a canonical `<prefix>_<uuidv7>` identifier for `kind`."""


class Uuid7IdGenerator:
    """Thread-safe monotonic RFC 9562 UUIDv7 generator owned by an injected service instance."""

    __slots__ = ("_clock", "_last_ms", "_last_seq", "_lock")

    def __init__(self, clock: Clock | None = None) -> None:
        """Initialize generator using fast wall clock unless a custom `Clock` is injected."""
        self._clock = None if (clock is None or type(clock) is SystemClock) else clock
        self._lock = threading.Lock()
        self._last_ms = 0
        self._last_seq = 0

    def generate_uuidv7(self) -> str:
        """Allocate one thread-safe strictly monotonic RFC 9562 UUIDv7 string."""
        rand_seed = int.from_bytes(os.urandom(2), "big") & 0x7FF
        with self._lock:
            ms = (
                time.time_ns() // 1_000_000
                if self._clock is None
                else int(self._clock.now_utc().timestamp() * 1000)
            )
            if ms <= self._last_ms:
                ms = self._last_ms
                self._last_seq = (self._last_seq + 1) & 0xFFF
                if self._last_seq == 0:
                    ms += 1
            else:
                self._last_seq = rand_seed
            if ms > _MAX_UUID7_MS:
                raise OverflowError("UUIDv7 48-bit millisecond timestamp exhausted.")
            self._last_ms = ms
            return _encode_uuidv7(ms, self._last_seq)

    def new_id(self, kind: EntityKind) -> str:
        """Generate a strictly monotonic `<prefix>_<uuidv7>` identifier for `kind`."""
        return f"{ENTITY_PREFIXES[kind]}_{self.generate_uuidv7()}"


def generate_uuidv7_str(*, timestamp_ms: int | None = None) -> str:
    """Generate an RFC 9562 UUIDv7 string via lock-guarded Python 3.14 stdlib `uuid.uuid7()`."""
    if timestamp_ms is None:
        with _STDLIB_UUID7_LOCK:
            return str(uuid.uuid7())
    if isinstance(timestamp_ms, bool) or not (0 <= timestamp_ms <= _MAX_UUID7_MS):
        raise ValueError(f"timestamp_ms must be in 0..{_MAX_UUID7_MS}, got {timestamp_ms!r}.")
    seq = int.from_bytes(os.urandom(2), "big") & 0xFFF
    return _encode_uuidv7(timestamp_ms, seq)


def new_id(kind: EntityKind, *, timestamp_ms: int | None = None) -> str:
    """Generate a stateless canonical `<prefix>_<uuidv7>` identifier for `kind`."""
    return f"{ENTITY_PREFIXES[kind]}_{generate_uuidv7_str(timestamp_ms=timestamp_ms)}"


def is_valid_id(value: str, kind: EntityKind) -> bool:
    """Return True when `value` matches `<prefix>_<uuidv7>` for `kind`."""
    prefix = f"{ENTITY_PREFIXES[kind]}_"
    return value.startswith(prefix) and bool(_UUID_HEX_RE.fullmatch(value[len(prefix) :]))


def is_valid_slug(value: str) -> bool:
    """Return True when `value` matches lowercase alphanumeric-hyphen slug rules."""
    return bool(SLUG_PATTERN.fullmatch(value))


def canonical_json_sha256(payload: object) -> str:
    """Compute a deterministic lowercase SHA-256 hex digest of a JSON-serializable object."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
