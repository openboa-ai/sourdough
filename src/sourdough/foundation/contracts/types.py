"""Branded domain identifiers and pure time/ID injection Protocols."""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Sequence
from typing import NewType, Protocol

AGENT_ID_PATTERN = r"[a-z][a-z0-9_-]{1,47}"
AGENT_ID_RE = re.compile(rf"^{AGENT_ID_PATTERN}$")

InstanceId = NewType("InstanceId", str)
AgentId = NewType("AgentId", str)
SubjectId = NewType("SubjectId", str)
ShiftId = NewType("ShiftId", str)
OutboxId = NewType("OutboxId", str)
FencingToken = NewType("FencingToken", int)
MinorAmount = NewType("MinorAmount", int)
CommitSha = NewType("CommitSha", str)
TraceId = NewType("TraceId", str)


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
