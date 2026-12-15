"""Canonical prefixed RFC 9562 UUIDv7 identifiers and slug validators."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, Final, Literal, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping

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


class IdGenerator(Protocol):
    """Injected canonical identifier generator owned by service instances."""

    def new_id(self, kind: EntityKind) -> str:
        """Return a canonical `<prefix>_<uuidv7>` identifier for `kind`."""


class Uuid7IdGenerator:
    """Thread-safe monotonic RFC 9562 UUIDv7 generator backed by Python 3.14 `uuid.uuid7()`."""

    __slots__ = ()
    # CPython's stdlib `uuid.uuid7()` mutates unlocked process-global state across `os.urandom`.
    _LOCK: ClassVar[threading.Lock] = threading.Lock()

    def generate_uuidv7(self) -> str:
        """Allocate one thread-safe strictly monotonic RFC 9562 UUIDv7 string."""
        with self._LOCK:
            return str(uuid.uuid7())

    def new_id(self, kind: EntityKind) -> str:
        """Generate a strictly monotonic `<prefix>_<uuidv7>` identifier for `kind`."""
        return f"{ENTITY_PREFIXES[kind]}_{self.generate_uuidv7()}"


def canonical_json_sha256(payload: object) -> str:
    """Compute a deterministic lowercase SHA-256 hex digest of a JSON-serializable object."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
