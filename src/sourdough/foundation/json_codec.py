"""Canonical typed JSON serialization and deserialization boundary for domain modules."""

from __future__ import annotations

import json
from collections.abc import Mapping

from pydantic import BaseModel

JsonObject = dict[str, object]
JsonMapping = Mapping[str, object]


def parse_json_value(raw: str | bytes | bytearray) -> object:
    """Parse a JSON string or bytes into a Python value (raises json.JSONDecodeError on failure)."""
    parsed: object = json.loads(raw)
    return parsed


def parse_json_object(
    raw: str | bytes | bytearray | None,
    *,
    default: JsonMapping | None = None,
    strict: bool = False,
) -> JsonObject:
    """Parse a JSON object; fails closed with ValueError in strict mode or returns default copy."""
    fallback = dict(default) if default is not None else {}
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if strict:
            raise ValueError("Expected non-empty JSON object string.")
        return fallback
    try:
        parsed: object = json.loads(raw)
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as exc:
        if strict:
            raise ValueError(f"Invalid JSON object: {exc}") from exc
        return fallback
    if not isinstance(parsed, dict):
        if strict:
            raise ValueError(f"Expected JSON object, got {type(parsed).__name__}.")
        return fallback
    return {str(k): v for k, v in parsed.items()}


def parse_json_list(
    raw: str | bytes | bytearray | None,
    *,
    strict: bool = False,
) -> list[object]:
    """Parse a JSON array; fails closed with ValueError in strict mode or returns an empty list."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if strict:
            raise ValueError("Expected non-empty JSON array string.")
        return []
    try:
        parsed: object = json.loads(raw)
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as exc:
        if strict:
            raise ValueError(f"Invalid JSON array: {exc}") from exc
        return []
    if not isinstance(parsed, list):
        if strict:
            raise ValueError(f"Expected JSON array, got {type(parsed).__name__}.")
        return []
    return list(parsed)


def parse_json_string_list(raw: str | bytes | bytearray | None) -> list[str]:
    """Parse a JSON array of non-empty strings, ignoring invalid payloads or non-string entries."""
    items = parse_json_list(raw)
    return [item for item in items if isinstance(item, str) and item.strip()]


def parse_json_model[TModel: BaseModel](
    raw: str | bytes | bytearray, model_cls: type[TModel]
) -> TModel:
    """Validate and deserialize JSON directly into a Pydantic v2 model."""
    return model_cls.model_validate_json(raw)


def dump_json(
    value: object,
    *,
    sort_keys: bool = True,
    indent: int | None = None,
    ensure_ascii: bool = True,
) -> str:
    """Serialize a structured value to canonical JSON text."""
    return json.dumps(value, sort_keys=sort_keys, indent=indent, ensure_ascii=ensure_ascii)


def dump_json_compact(
    value: object,
    *,
    sort_keys: bool = True,
    ensure_ascii: bool = True,
) -> str:
    """Serialize a structured value to compact canonical JSON without spaces."""
    return json.dumps(
        value,
        sort_keys=sort_keys,
        separators=(",", ":"),
        ensure_ascii=ensure_ascii,
    )


def dump_json_model(model: BaseModel) -> str:
    """Serialize a Pydantic v2 model directly to JSON."""
    return model.model_dump_json()


def json_dict(value: object) -> JsonObject:
    """Return a shallow string-keyed dict copy if value is a Mapping, otherwise an empty dict."""
    if not isinstance(value, Mapping):
        return {}
    return {str(k): v for k, v in value.items()}


__all__ = [
    "JsonMapping",
    "JsonObject",
    "dump_json",
    "dump_json_compact",
    "dump_json_model",
    "json_dict",
    "parse_json_list",
    "parse_json_model",
    "parse_json_object",
    "parse_json_string_list",
    "parse_json_value",
]
