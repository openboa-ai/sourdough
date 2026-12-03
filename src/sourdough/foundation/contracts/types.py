"""Branded domain identifiers and pure time/ID injection Protocols."""

from __future__ import annotations

import time
import uuid
from typing import NewType, Protocol

InstanceId = NewType("InstanceId", str)
AgentId = NewType("AgentId", str)
SubjectId = NewType("SubjectId", str)
ShiftId = NewType("ShiftId", str)
OutboxId = NewType("OutboxId", str)
FencingToken = NewType("FencingToken", int)
MinorAmount = NewType("MinorAmount", int)
CommitSha = NewType("CommitSha", str)
TraceId = NewType("TraceId", str)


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
