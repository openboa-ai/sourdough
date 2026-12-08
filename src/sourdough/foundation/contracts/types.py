"""Branded domain identifiers and pure time/ID injection Protocols."""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Sequence
from typing import Protocol

AGENT_ID_PATTERN = r"[a-z][a-z0-9_-]{1,47}"
AGENT_ID_RE = re.compile(rf"^{AGENT_ID_PATTERN}$")
CONNECTOR_NAME_PATTERN = r"[a-z][a-z0-9_-]{0,63}"
CONNECTOR_NAME_RE = re.compile(rf"^{CONNECTOR_NAME_PATTERN}$")


def normalize_agent_id(actor_or_agent: str) -> str:
    """Strip optional '@' and 'agent:' prefixes from an agent identifier."""
    return actor_or_agent.strip().removeprefix("@").removeprefix("agent:").strip()


def is_board_principal(actor_id: str | None, admin_ids: Sequence[str] | None = None) -> bool:
    """Return True iff actor_id is an authorized Board principal."""
    if not actor_id:
        return False
    clean = actor_id.strip()
    if admin_ids is not None:
        return clean in admin_ids
    return clean == "board" or clean.startswith("board:")


class Clock(Protocol):
    """Injectable monotonic/wall-clock time source (nanoseconds since Unix epoch)."""

    def now_ns(self) -> int: ...


class IdGenerator(Protocol):
    """Injectable unique identifier generator."""

    def new_id(self, prefix: str = "") -> str: ...


class SystemClock:
    """Default wall-clock implementation returning Unix epoch nanoseconds."""

    def now_ns(self) -> int:
        return time.time_ns()


class UuidIdGenerator:
    """Default UUIDv7-ordered identifier generator (falls back to uuid4 if unavailable)."""

    def new_id(self, prefix: str = "") -> str:
        raw = str(uuid.uuid7()) if hasattr(uuid, "uuid7") else str(uuid.uuid4())
        return f"{prefix}_{raw}" if prefix else raw


def normalize_usd_micro(
    amount_minor: int,
    currency: str | None,
    minor_exponent: int | None,
) -> int:
    """Normalize a USD minor amount at any exponent (0..9) to USD millionths (exponent 6)."""
    if amount_minor <= 0:
        return 0
    curr = (currency or "USD").strip().upper()
    if curr != "USD":
        raise ValueError(
            f"Budget USD guardrails only support USD rate cards; got unsupported currency '{curr}'."
        )
    exp = 6 if minor_exponent is None else int(minor_exponent)
    if exp < 0 or exp > 9:
        raise ValueError(f"Unsupported minor_exponent '{exp}' for USD budget normalization.")
    if exp == 6:
        return int(amount_minor)
    if exp < 6:
        return int(amount_minor) * int(10 ** (6 - exp))
    divisor = int(10 ** (exp - 6))
    return (int(amount_minor) + divisor - 1) // divisor
