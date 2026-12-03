"""Shared pure dot-delimited topic validator & wildcard matcher (* single, > trailing)."""

from __future__ import annotations

import re

from sourdough.foundation.errors import ValidationFailedError

_TOKEN_RE = re.compile(r"^[a-z0-9_-]+$")


def validate_topic(topic: str) -> str:
    """Validate a concrete dot-delimited lowercase event topic (no wildcards)."""
    if not topic or topic.startswith(".") or topic.endswith(".") or ".." in topic:
        raise ValidationFailedError(f"Invalid event topic '{topic}'.")
    parts = topic.split(".")
    if any(not _TOKEN_RE.match(part) for part in parts):
        raise ValidationFailedError(
            f"Event topic '{topic}' must use lowercase alphanumeric/underscore/hyphen tokens."
        )
    return topic


def validate_topic_filter(pattern: str, *, allow_catch_all: bool = False) -> str:
    """Validate a dot-delimited wildcard filter (* single token, > final multi-token suffix)."""
    if not pattern or pattern.startswith(".") or pattern.endswith(".") or ".." in pattern:
        raise ValidationFailedError(f"Invalid topic pattern '{pattern}'.")
    if not allow_catch_all and pattern in {">", "*"}:
        raise ValidationFailedError(
            f"Catch-all subscription pattern '{pattern}' is forbidden (core-os-design §3.4).",
            hint="Subscribe to a specific prefix such as 'work.*' or 'connector.billing.>'.",
        )
    tokens = pattern.split(".")
    for idx, tok in enumerate(tokens):
        if tok == ">":
            if idx != len(tokens) - 1:
                raise ValidationFailedError(f"Wildcard '>' must appear last in '{pattern}'.")
        elif tok == "*":
            continue
        elif not _TOKEN_RE.match(tok):
            raise ValidationFailedError(f"Invalid token '{tok}' in topic pattern '{pattern}'.")
    return pattern


def topic_matches(pattern: str, topic: str) -> bool:
    """Match a dot-delimited topic against a wildcard pattern (* single token, > suffix)."""
    p_tokens = pattern.split(".")
    t_tokens = topic.split(".")
    for idx, p_tok in enumerate(p_tokens):
        if p_tok == ">":
            return idx < len(t_tokens)
        if idx >= len(t_tokens):
            return False
        if p_tok != "*" and p_tok != t_tokens[idx]:
            return False
    return len(p_tokens) == len(t_tokens)
