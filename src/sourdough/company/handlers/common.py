"""Shared ActionSpec, typed Pydantic v2 action wrapper & cursor pagination."""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Annotated, TypedDict, Unpack

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.errors import ValidationFailedError, teaching_refusal
from sourdough.foundation.json_codec import JsonMapping

DEFAULT_PAGE_LIMIT = 20
MAX_PAGE_LIMIT = 100

ActionHandlerFn = Callable[[ActionCallRequest], Awaitable[JsonMapping]]
ResourceFn = Callable[[ActionCallRequest], str]
ContextFn = Callable[[ActionCallRequest], JsonMapping]
IsReadOnlyFn = Callable[[JsonMapping], bool]


class TypedActionHooks(TypedDict, total=False):
    """Optional IAM resource, ABAC context, and read-only predicate hooks for typed_action."""

    resource_fn: ResourceFn | None
    context_fn: ContextFn | None
    is_read_only_fn: IsReadOnlyFn | None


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


_PYDANTIC_EXPECTED_MAP: dict[str, tuple[str, str]] = {
    "missing": ("required field constraint", "a non-null value for the required field"),
    "extra_forbidden": ("strict schema constraint", "only documented fields from sd describe"),
    "string_type": ("type constraint", "a string"),
    "string_too_short": ("minimum length constraint", "a non-empty string"),
    "string_too_long": ("maximum length constraint", "a shorter string within schema bounds"),
    "int_type": ("type constraint", "an integer"),
    "int_parsing": ("type constraint", "an integer"),
    "bool_type": ("type constraint", "a boolean (true or false)"),
    "bool_parsing": ("type constraint", "a boolean (true or false)"),
    "dict_type": ("type constraint", "a JSON object"),
    "list_type": ("type constraint", "a JSON array"),
    "literal_error": ("allowed values constraint", "one of the documented enum values"),
    "greater_than_equal": ("minimum bound constraint", "a number meeting the minimum bound"),
    "less_than_equal": ("maximum bound constraint", "a number within the maximum bound"),
}


def format_validation_error(action: str, exc: ValidationError) -> ValidationFailedError:
    """Convert Pydantic ValidationError into a concise 1-sentence Teaching Refusal."""
    errors = exc.errors()
    first = errors[0] if errors else None
    loc = ".".join(str(p) for p in first.get("loc", ())) if first else ""
    err_type = str(first.get("type", "validation_error")) if first else "validation_error"
    rule, expected = _PYDANTIC_EXPECTED_MAP.get(
        err_type,
        (f"schema rule '{err_type}'", f"a valid value per 'sd describe {action}'"),
    )
    if err_type == "literal_error" and first and isinstance(first.get("ctx"), Mapping):
        exp = first["ctx"].get("expected")
        if isinstance(exp, str) and exp.strip():
            expected = f"one of {exp.strip()}"
    field_path = f"{action}.{loc}" if loc else action
    return teaching_refusal(
        field_path,
        rule,
        expected,
        hint=f"Run 'sd describe {action}' to inspect the exact JSON schema and required fields.",
        recovery=[{"action": "describe", "command": f"sd describe {action}"}],
        details={
            "action": action,
            "fields": [".".join(str(p) for p in e.get("loc", ())) or "args" for e in errors[:5]],
        },
    )


def typed_action[M: ActionArgsModel](
    model_cls: type[M],
    handler: Callable[[ActionCallRequest, M], Awaitable[JsonMapping]],
    *,
    descriptor: ActionDescriptor,
    **hooks: Unpack[TypedActionHooks],
) -> ActionSpec:
    """Bind a Pydantic v2 input model as the single source for schema & runtime validation."""
    bound_desc = replace(descriptor, input_schema=model_cls.model_json_schema())

    async def _wrapped(req: ActionCallRequest) -> JsonMapping:
        try:
            parsed = model_cls.model_validate(dict(req.args))
        except ValidationError as exc:
            raise format_validation_error(bound_desc.name, exc) from exc
        return await handler(req, parsed)

    return ActionSpec(
        descriptor=bound_desc,
        handler=_wrapped,
        resource_fn=hooks.get("resource_fn"),
        context_fn=hooks.get("context_fn"),
        is_read_only_fn=hooks.get("is_read_only_fn"),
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
        raise teaching_refusal(
            "cursor",
            "opaque cursor format",
            "a valid pagination cursor returned by a prior page",
        ) from exc
    if offset < 0:
        raise teaching_refusal(
            "cursor",
            "minimum bound (>= 0)",
            "a valid non-negative pagination cursor",
        )
    return offset


def paginate_items[T](
    items: Sequence[T],
    *,
    cursor: str | None = None,
    limit: int | None = None,
) -> tuple[list[T], str | None]:
    """Slice items using opaque cursor pagination (default 20, hard max 100)."""
    offset = decode_cursor(cursor)
    page_size = DEFAULT_PAGE_LIMIT if limit is None else max(1, min(int(limit), MAX_PAGE_LIMIT))
    page = list(items[offset : offset + page_size])
    next_cursor = encode_cursor(offset + page_size) if offset + page_size < len(items) else None
    return page, next_cursor
