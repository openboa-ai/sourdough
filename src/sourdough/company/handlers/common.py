"""Shared ActionSpec, cursor pagination (default 20 / max 100) & argument helpers."""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.errors import ValidationFailedError

DEFAULT_PAGE_LIMIT = 20
MAX_PAGE_LIMIT = 100

ActionHandlerFn = Callable[[ActionCallRequest], Awaitable[Mapping[str, Any]]]
ResourceFn = Callable[[ActionCallRequest], str]
ContextFn = Callable[[ActionCallRequest], Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class ActionSpec:
    """Registered Core action binding its introspectable descriptor to an async handler."""

    descriptor: ActionDescriptor
    handler: ActionHandlerFn
    resource_fn: ResourceFn | None = None
    context_fn: ContextFn | None = None


def encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode("ascii")).decode("ascii")


def decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("ascii")
        offset = int(raw)
    except ValueError as exc:
        raise ValidationFailedError(f"Invalid pagination cursor '{cursor}'.") from exc
    if offset < 0:
        raise ValidationFailedError("Pagination cursor cannot be negative.")
    return offset


def paginate_items[T](
    items: Sequence[T],
    *,
    cursor: str | None = None,
    limit: int | None = None,
) -> tuple[list[T], str | None]:
    """Slice items using opaque cursor pagination (default 20, hard max 100, REQ-API-05)."""
    offset = decode_cursor(cursor)
    page_size = DEFAULT_PAGE_LIMIT if limit is None else max(1, min(int(limit), MAX_PAGE_LIMIT))
    page = list(items[offset : offset + page_size])
    next_cursor = encode_cursor(offset + page_size) if offset + page_size < len(items) else None
    return page, next_cursor


def require_str(args: Mapping[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValidationFailedError(f"Required string field '{key}' is missing or empty.")
    return val.strip()


def optional_str(args: Mapping[str, Any], key: str) -> str | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValidationFailedError(f"Field '{key}' must be a string.")
    return val


def optional_int(args: Mapping[str, Any], key: str) -> int | None:
    val = args.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationFailedError(f"Field '{key}' must be an integer.")
    return val


def str_tuple(args: Mapping[str, Any], key: str) -> tuple[str, ...]:
    val = args.get(key)
    if val is None:
        return ()
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ValidationFailedError(f"Field '{key}' must be a list of strings.")
    return tuple(val)
