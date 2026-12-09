"""Shared secret redaction utilities decoupled from SecretStore backends."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import overload

REDACTED_SENTINEL = "__SOURDOUGH_REDACTED__"
MAX_SCRUB_DEPTH = 16

_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "private_key",
    "access_key",
    "client_secret",
    "webhook_signature",
    "cookie",
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)(x-api-key\s*[:=]\s*)([^\s,;\"']+)"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{12,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"(?i)\b(password|passwd|secret|api_key|access_token|refresh_token)\s*[:=]\s*([^\s,;\"']{6,})"
    ),
)


_NON_SECRET_COUNTER_KEYS: frozenset[str] = frozenset(
    {
        "fencing_token",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "peak_context_tokens",
        "reasoning_tokens",
        "total_input_tokens",
        "total_output_tokens",
        "total_cached_tokens",
        "max_peak_context_tokens",
        "total_reasoning_tokens",
        "context_window_tokens",
        "prompt_tokens",
        "completion_tokens",
        "delta_tokens",
    }
)


def _is_sensitive_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    if normalized in _NON_SECRET_COUNTER_KEYS:
        return False
    return any(tok in normalized for tok in _SENSITIVE_KEY_TOKENS)


def scrub_text(text: str) -> str:
    """Replace recognized secret patterns in text with REDACTED_SENTINEL."""
    if not text:
        return text
    result = text
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            result = pattern.sub(rf"\1{REDACTED_SENTINEL}", result)
        elif pattern.groups == 1:
            result = pattern.sub(rf"\1 {REDACTED_SENTINEL}", result)
        else:
            result = pattern.sub(REDACTED_SENTINEL, result)
    return result


def contains_raw_secret(text: str) -> bool:
    """Return True if text matches any known raw credential pattern."""
    return any(pattern.search(text) is not None for pattern in _SECRET_PATTERNS)


def contains_redacted_sentinel(value: object, *, _depth: int = 0) -> bool:
    """Return True if value contains the reserved REDACTED_SENTINEL literal anywhere."""
    if _depth > MAX_SCRUB_DEPTH:
        return False
    if isinstance(value, str):
        return REDACTED_SENTINEL in value
    if isinstance(value, Mapping):
        return any(
            contains_redacted_sentinel(k, _depth=_depth + 1)
            or contains_redacted_sentinel(v, _depth=_depth + 1)
            for k, v in value.items()
        )
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(contains_redacted_sentinel(item, _depth=_depth + 1) for item in value)
    return False


@overload
def scrub_value(value: Mapping[str, object], *, _depth: int = 0) -> dict[str, object]: ...


@overload
def scrub_value(value: str, *, _depth: int = 0) -> str: ...


@overload
def scrub_value(value: bytes, *, _depth: int = 0) -> str: ...


@overload
def scrub_value(value: list[object], *, _depth: int = 0) -> list[object]: ...


@overload
def scrub_value(value: object, *, _depth: int = 0) -> object: ...


def scrub_value(value: object, *, _depth: int = 0) -> object:
    """Recursively redact sensitive keys and raw secret patterns in structured values."""
    if _depth >= MAX_SCRUB_DEPTH:
        return REDACTED_SENTINEL if isinstance(value, str) and contains_raw_secret(value) else value
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, bytes):
        return scrub_text(value.decode("utf-8", errors="replace"))
    if isinstance(value, Mapping):
        cleaned: dict[str, object] = {}
        for raw_key, raw_val in value.items():
            key_str = str(raw_key)
            if _is_sensitive_key(key_str) and raw_val not in (None, ""):
                cleaned[key_str] = REDACTED_SENTINEL
            else:
                cleaned[key_str] = scrub_value(raw_val, _depth=_depth + 1)
        return cleaned
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [scrub_value(item, _depth=_depth + 1) for item in value]
    return value
