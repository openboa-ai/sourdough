"""Pure-stdlib pattern matching, thread-key derivation, and provider/adapter normalization SSOT.

Shared across Tier 0, Zone 1 (Agent), and Zone 2 (Company) with zero zone or SQLite imports.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from hashlib import sha256
from typing import Any

from ..errors import DomainRefused

SAFE_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", re.ASCII)
_THREAD_SLUG_CLEAN_RE = re.compile(r"[^a-zA-Z0-9._-]+")

PROVIDER_ALIASES: Mapping[str, str] = {
    "google_gemini_cli": "gemini",
    "gemini_cli": "gemini",
    "google": "gemini",
    "openai_codex": "openai",
    "openai_codex_cli": "openai",
    "codex_cli": "openai",
}

PROXY_ADAPTER_ALIASES: Mapping[str, str] = {
    "company_proxy": "company_proxy",
    "openai_api": "company_proxy",
    "anthropic_api": "company_proxy",
    "gemini_api": "company_proxy",
}


def validate_safe_name(name: str, label: str = "name") -> str:
    """Validate an internal identifier against SAFE_NAME_RE (ASCII, no '..' or newlines)."""
    if (
        not isinstance(name, str)
        or "\n" in name
        or "\r" in name
        or "\x00" in name
        or SAFE_NAME_RE.fullmatch(name) is None
        or name in (".", "..")
        or ".." in name
    ):
        raise DomainRefused(f"Invalid {label}: {name!r}")
    return name


def match_pattern(pattern: str, value: str) -> bool:
    """Match an action or resource pattern (exact, '*', or trailing '*' prefix glob)."""
    pat = (pattern or "").strip()
    val = (value or "").strip()
    if not pat:
        return False
    if pat == "*":
        return True
    if pat.endswith("*"):
        return val.startswith(pat[:-1])
    return pat == val


def is_pattern_subset(child: str, parent: str) -> bool:
    """Return True iff every value matching child also matches parent."""
    c = (child or "").strip()
    p = (parent or "").strip()
    if not c or not p:
        return False
    if p == "*":
        return True
    if p.endswith("*"):
        prefix = p[:-1]
        if c == "*":
            return False
        if c.endswith("*"):
            return c[:-1].startswith(prefix)
        return c.startswith(prefix)
    return not c.endswith("*") and c == p


def pattern_subsumes(curr_pat: str, prev_pat: str) -> bool:
    """Return True if resource pattern curr_pat covers every resource matched by prev_pat."""
    return is_pattern_subset(prev_pat, curr_pat)


def patterns_overlap(pattern_a: str, pattern_b: str) -> bool:
    """Return True iff there exists at least one non-empty string matching both patterns."""
    return is_pattern_subset(pattern_a, pattern_b) or is_pattern_subset(
        pattern_b, pattern_a
    )


def _safe_thread_slug(raw: str) -> str:
    cleaned = _THREAD_SLUG_CLEAN_RE.sub("_", (raw or "").strip()).strip("._-")
    cleaned = cleaned.replace("..", "_")
    if not cleaned:
        cleaned = "default"
    return cleaned[:54]


def _hashed_thread_key(prefix: str, raw: str) -> str:
    """Build a bounded, collision-resistant SAFE_NAME_RE thread key from the full raw identifier."""
    raw_str = (raw or "").strip()
    digest = sha256(raw_str.encode("utf-8")).hexdigest()[:12]
    slug = _safe_thread_slug(raw_str)[:42]
    return f"{prefix}_{slug}_{digest}"


def extract_approval_origin_thread_key(
    payload: Mapping[str, Any] | None,
) -> str | None:
    """Extract and validate ``_origin_thread_key`` from an ``approval:decided`` payload."""
    if not isinstance(payload, Mapping):
        return None
    event_payload = payload.get("event_payload")
    req_payload: Any = None
    if isinstance(event_payload, Mapping):
        req_payload = event_payload.get("request_payload")
    if not isinstance(req_payload, Mapping):
        req_payload = payload.get("request_payload")
    if not isinstance(req_payload, Mapping):
        return None
    origin = req_payload.get("_origin_thread_key")
    if isinstance(origin, str) and origin.strip():
        try:
            return validate_safe_name(origin.strip(), "origin_thread_key")
        except DomainRefused:
            return None
    return None


def session_batch_thread_key(
    *,
    topic: str,
    resource_ref: str,
    payload: Mapping[str, Any] | None,
) -> str | None:
    """Return the canonical resumable session thread_key for an item, or None for Fresh-Shift items."""
    clean_topic = (topic or "").strip()
    clean_ref = (resource_ref or "").strip()
    if clean_topic == "message:posted" and clean_ref.startswith("channel:"):
        channel_id = clean_ref[len("channel:") :]
        return _hashed_thread_key("ch", channel_id)
    if clean_topic == "approval:decided":
        return extract_approval_origin_thread_key(payload)
    return None


def derive_thread_key(
    *,
    topic: str,
    resource_ref: str,
    payload: Mapping[str, Any] | None,
    run_id: str,
) -> str:
    """Derive a canonical SAFE_NAME_RE session thread_key deterministically across Zone 1 & Zone 2."""
    resumable = session_batch_thread_key(
        topic=topic, resource_ref=resource_ref, payload=payload
    )
    if resumable is not None:
        return resumable
    return _hashed_thread_key("shift", run_id)


def normalize_provider_name(raw: str) -> str:
    """Normalize provider aliases (CLI or API names) to canonical provider keys."""
    clean = (raw or "").strip().lower()
    return PROVIDER_ALIASES.get(clean, clean)


def normalize_adapter_name(raw: str) -> str:
    """Normalize proxy adapter aliases (openai_api/anthropic_api/gemini_api -> company_proxy)."""
    clean = (raw or "").strip().lower()
    return PROXY_ADAPTER_ALIASES.get(clean, clean)


__all__ = [
    "PROVIDER_ALIASES",
    "PROXY_ADAPTER_ALIASES",
    "SAFE_NAME_RE",
    "derive_thread_key",
    "extract_approval_origin_thread_key",
    "is_pattern_subset",
    "match_pattern",
    "normalize_adapter_name",
    "normalize_provider_name",
    "pattern_subsumes",
    "patterns_overlap",
    "session_batch_thread_key",
    "validate_safe_name",
]
