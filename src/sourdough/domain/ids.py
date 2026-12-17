"""Canonical prefixed UUIDv7 identifiers and W3C trace/span helpers."""

from __future__ import annotations

import re
import secrets
import uuid
from types import MappingProxyType
from typing import Final, Literal

EntityName = Literal[
    "company",
    "agent",
    "workspace",
    "trigger",
    "work",
    "run",
    "changeset",
    "finding",
    "proposal",
    "connector",
    "secret",
    "external_action",
    "external_signal",
    "audit",
]

ENTITY_PREFIXES: Final[MappingProxyType[str, str]] = MappingProxyType(
    {
        "company": "cmp",
        "agent": "agt",
        "workspace": "wsp",
        "trigger": "trg",
        "work": "wrk",
        "run": "run",
        "changeset": "chg",
        "finding": "fnd",
        "proposal": "prp",
        "connector": "con",
        "secret": "sec",
        "external_action": "act",
        "external_signal": "sig",
        "audit": "aud",
    }
)

_UUID_HEX_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)


def new_id(entity: EntityName) -> str:
    """Generate a canonical `<prefix>_<uuidv7>` identifier for `entity`."""
    prefix = ENTITY_PREFIXES[entity]
    return f"{prefix}_{uuid.uuid7()}"


def is_valid_id(value: str, entity: EntityName) -> bool:
    """Return True when `value` matches `<prefix>_<uuid>` for `entity`."""
    prefix = f"{ENTITY_PREFIXES[entity]}_"
    if not value.startswith(prefix):
        return False
    return _UUID_HEX_RE.fullmatch(value[len(prefix) :]) is not None


def new_trace_id() -> str:
    """Generate a lowercase 32-hex W3C trace identifier."""
    return secrets.token_hex(16)


def new_span_id() -> str:
    """Generate a lowercase 16-hex W3C span identifier."""
    return secrets.token_hex(8)


def new_ephemeral_token() -> str:
    """Generate a CSPRNG URL-safe bearer token (256-bit entropy)."""
    return secrets.token_urlsafe(32)
