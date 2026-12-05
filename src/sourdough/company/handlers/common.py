"""Shared ActionSpec, typed Pydantic v2 action wrapper & cursor pagination (REQ-REF-06)."""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.errors import ValidationFailedError

DEFAULT_PAGE_LIMIT = 20
MAX_PAGE_LIMIT = 100

ActionHandlerFn = Callable[[ActionCallRequest], Awaitable[Mapping[str, Any]]]
ResourceFn = Callable[[ActionCallRequest], str]
ContextFn = Callable[[ActionCallRequest], Mapping[str, Any]]
IsReadOnlyFn = Callable[[Mapping[str, Any]], bool]

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ActionArgsModel(BaseModel):
    """Base Pydantic v2 model for Core action inputs (strict unknown-field rejection)."""

    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True, slots=True)
class ActionSpec:
    """Registered Core action binding its introspectable descriptor to an async handler."""

    descriptor: ActionDescriptor
    handler: ActionHandlerFn
    resource_fn: ResourceFn | None = None
    context_fn: ContextFn | None = None
    is_read_only_fn: IsReadOnlyFn | None = None


def format_validation_error(action: str, exc: ValidationError) -> ValidationFailedError:
    """Convert Pydantic ValidationError into a self-correcting 422 ValidationFailedError."""
    parts: list[str] = []
    for err in exc.errors()[:5]:
        loc = ".".join(str(p) for p in err.get("loc", ()))
        msg = str(err.get("msg", "invalid value"))
        parts.append(f"{loc}: {msg}" if loc else msg)
    detail = "; ".join(parts) or str(exc)
    return ValidationFailedError(
        f"Invalid arguments for '{action}': {detail}",
        hint=f"Run 'sd describe {action}' to inspect the exact JSON schema and required fields.",
    )


def typed_action[M: ActionArgsModel](
    model_cls: type[M],
    handler: Callable[[ActionCallRequest, M], Awaitable[Mapping[str, Any]]],
    *,
    descriptor: ActionDescriptor,
    resource_fn: ResourceFn | None = None,
    context_fn: ContextFn | None = None,
    is_read_only_fn: IsReadOnlyFn | None = None,
) -> ActionSpec:
    """Bind a Pydantic v2 input model as the single source for schema & runtime validation."""
    bound_desc = replace(descriptor, input_schema=model_cls.model_json_schema())

    async def _wrapped(req: ActionCallRequest) -> Mapping[str, Any]:
        try:
            parsed = model_cls.model_validate(dict(req.args))
        except ValidationError as exc:
            raise format_validation_error(bound_desc.name, exc) from exc
        return await handler(req, parsed)

    return ActionSpec(
        descriptor=bound_desc,
        handler=_wrapped,
        resource_fn=resource_fn,
        context_fn=context_fn,
        is_read_only_fn=is_read_only_fn,
    )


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
