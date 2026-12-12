"""Canonical prefixed UUIDv7 identifiers and slug validators matching glossary.md §3.1."""

from __future__ import annotations

import os
import re
import threading
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    from collections.abc import Mapping

EntityKind = Literal[
    "company",
    "member",
    "device",
    "pairing_invite",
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

# Single source of truth for all 14 canonical entity prefixes (1:1 parity with glossary.md §3.1).
ENTITY_PREFIXES: Final[Mapping[EntityKind, str]] = MappingProxyType(
    {
        "company": "cmp",
        "member": "mem",
        "device": "dev",
        "pairing_invite": "inv",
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


class _Uuid7Generator:
    """Thread-safe monotonic RFC 9562 UUIDv7 state holder."""

    __slots__ = ("_last_ms", "_last_seq", "_lock")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_ms = 0
        self._last_seq = 0

    def next_ms_and_seq(self) -> tuple[int, int]:
        """Atomically allocate a strictly monotonic `(ms, seq)` pair."""
        rand_seed = int.from_bytes(os.urandom(2), "big") & 0x7FF
        with self._lock:
            ms = time.time_ns() // 1_000_000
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
            return ms, self._last_seq


_DEFAULT_GENERATOR: Final[_Uuid7Generator] = _Uuid7Generator()


def generate_uuidv7_str(*, timestamp_ms: int | None = None) -> str:
    """Generate a thread-safe monotonic RFC 9562 UUIDv7 string.

    Explicit `timestamp_ms` generates a standalone UUIDv7 at that timestamp without mutating
    process-global monotonic state.
    """
    if timestamp_ms is not None:
        if isinstance(timestamp_ms, bool) or not (0 <= timestamp_ms <= _MAX_UUID7_MS):
            raise ValueError(f"timestamp_ms must be in 0..{_MAX_UUID7_MS}, got {timestamp_ms!r}.")
        ms = timestamp_ms
        seq = int.from_bytes(os.urandom(2), "big") & 0xFFF
    else:
        ms, seq = _DEFAULT_GENERATOR.next_ms_and_seq()

    rand_b = int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1)
    value = (ms << 80) | (0x7 << 76) | (seq << 64) | (0x2 << 62) | rand_b
    raw = f"{value:032x}"
    return f"{raw[0:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:32]}"


def new_id(kind: EntityKind, *, timestamp_ms: int | None = None) -> str:
    """Generate a canonical `<prefix>_<uuidv7>` identifier for a first-class entity."""
    prefix = ENTITY_PREFIXES[kind]
    return f"{prefix}_{generate_uuidv7_str(timestamp_ms=timestamp_ms)}"


def new_trace_id(*, timestamp_ms: int | None = None) -> str:
    """Generate a 32-char lowercase hex trace identifier."""
    return generate_uuidv7_str(timestamp_ms=timestamp_ms).replace("-", "")


def is_valid_id(value: str, kind: EntityKind) -> bool:
    """Verify that `value` matches `<prefix>_<uuidv7>` for `kind`."""
    prefix = f"{ENTITY_PREFIXES[kind]}_"
    if not value.startswith(prefix):
        return False
    return bool(_UUID_HEX_RE.fullmatch(value[len(prefix) :]))


def is_valid_slug(value: str) -> bool:
    """Verify lowercase alphanumeric/hyphen slug constraint (`1..63` chars)."""
    return bool(SLUG_PATTERN.fullmatch(value))
