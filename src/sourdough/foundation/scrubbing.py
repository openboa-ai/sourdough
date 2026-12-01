"""Single-source-of-truth pure-stdlib secret and invisible-character scrubber.

Shared across Tier 0 (desk_fs, logging_utils), Zone 1 (dreamer), and Zone 2 (CompanyVault).
Zero zone or SQLite dependencies.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from typing import Any

INVISIBLE_CONTROL_RE = re.compile(
    r"[\U000E0000-\U000E007F\u202A-\u202E\u2066-\u2069\u200E\u200F\u200B\u200C\uFEFF]+"
)
SECRET_KEY_RE = re.compile(
    r"(secret|token|password|passwd|api[_-]?key|authorization|credential|private[_-]?key|cookie)",
    re.I,
)
BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.I)
URL_BASIC_AUTH_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")
URL_RE = re.compile(r"https?://[^\s<>\"')]+")
SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "api_key",
        "apikey",
        "key",
        "secret",
        "password",
        "access_token",
        "auth",
        "sig",
        "signature",
    }
)
PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
CREDENTIAL_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_-])AKIA[0-9A-Z]{16}"),
    re.compile(r"(?<![A-Za-z0-9_-])ASIA[0-9A-Z]{16}"),
    re.compile(r"(?<![A-Za-z0-9_-])gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{10,}"),
)


def strip_invisible_control_chars(text: str) -> str:
    """Remove invisible Unicode Tag, BiDi override/isolate, and zero-width formatter characters."""
    if not text:
        return text
    return INVISIBLE_CONTROL_RE.sub("", text)


def _scrub_kv_segment_string(raw: str) -> tuple[str, int]:
    """Redact sensitive percent-decoded key=value segments (>= 8 chars) in URL query or fragment."""
    if not raw or "=" not in raw:
        return raw, 0
    redacted = 0
    changed = False
    rebuilt_parts: list[str] = []
    for segment in raw.split("&"):
        if "=" not in segment:
            rebuilt_parts.append(segment)
            continue
        raw_k, raw_v = segment.split("=", 1)
        decoded_k = urllib.parse.unquote_plus(raw_k).strip().lower()
        decoded_v = urllib.parse.unquote_plus(raw_v)
        if (
            decoded_k in SENSITIVE_QUERY_KEYS
            and decoded_v != "[REDACTED]"
            and len(decoded_v) >= 8
        ):
            rebuilt_parts.append(f"{raw_k}=[REDACTED]")
            redacted += 1
            changed = True
        else:
            rebuilt_parts.append(segment)
    if not changed:
        return raw, 0
    return "&".join(rebuilt_parts), redacted


def scrub_url_secrets(text: str) -> tuple[str, int]:
    """Redact sensitive query and fragment parameters inside HTTP(S) URLs."""
    redacted_total = 0

    def _replace_url(match: re.Match[str]) -> str:
        nonlocal redacted_total
        raw_url = match.group(0)
        trailing = ""
        while raw_url and raw_url[-1] in ".,;:!?":
            trailing = raw_url[-1] + trailing
            raw_url = raw_url[:-1]
        try:
            parsed = urllib.parse.urlsplit(raw_url)
        except ValueError:
            return match.group(0)
        new_query, n_q = _scrub_kv_segment_string(parsed.query)
        new_frag, n_f = _scrub_kv_segment_string(parsed.fragment)
        if n_q == 0 and n_f == 0:
            return match.group(0)
        redacted_total += n_q + n_f
        rebuilt = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, new_query, new_frag)
        )
        return rebuilt + trailing

    return URL_RE.sub(_replace_url, text), redacted_total


def scrub_secret_patterns_with_count(
    text: str,
    *,
    extra_secrets: Sequence[str] = (),
) -> tuple[str, int]:
    """Strip invisible control chars and redact secrets; return (scrubbed_text, redacted_count)."""
    if not text:
        return text, 0
    cleaned = strip_invisible_control_chars(text)
    total = 0

    cleaned, n_bearer = BEARER_RE.subn(r"\1[REDACTED]", cleaned)
    total += n_bearer

    if extra_secrets:
        for secret in extra_secrets:
            if secret and secret in cleaned:
                occ = cleaned.count(secret)
                cleaned = cleaned.replace(secret, "[REDACTED]")
                total += occ

    cleaned, n_basic = URL_BASIC_AUTH_RE.subn(r"\1[REDACTED]:[REDACTED]@", cleaned)
    total += n_basic

    cleaned, n_url = scrub_url_secrets(cleaned)
    total += n_url

    cleaned, n_pem = PEM_PRIVATE_KEY_RE.subn("[REDACTED]", cleaned)
    total += n_pem

    for pat in CREDENTIAL_TOKEN_PATTERNS:
        cleaned, n_tok = pat.subn("[REDACTED]", cleaned)
        total += n_tok

    return cleaned, total


def scrub_secret_patterns(
    text: str,
    *,
    extra_secrets: Sequence[str] = (),
) -> str:
    """Convenience wrapper returning only scrubbed text."""
    cleaned, _count = scrub_secret_patterns_with_count(
        text, extra_secrets=extra_secrets
    )
    return cleaned


def scrub_structured_value(
    value: Any,
    *,
    text_scrubber: Callable[[str], str] = scrub_secret_patterns,
    opaque_types: tuple[type[Any], ...] = (),
) -> Any:
    """Recursively scrub strings and sensitive mapping keys in arbitrary structured data."""
    if opaque_types and isinstance(value, opaque_types):
        return "[REDACTED]"
    if isinstance(value, str):
        return text_scrubber(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if SECRET_KEY_RE.search(key_str):
                out[key_str] = "[REDACTED]"
            else:
                out[key_str] = scrub_structured_value(
                    v, text_scrubber=text_scrubber, opaque_types=opaque_types
                )
        return out
    if isinstance(value, list):
        return [
            scrub_structured_value(
                item, text_scrubber=text_scrubber, opaque_types=opaque_types
            )
            for item in value
        ]
    if isinstance(value, tuple):
        return [
            scrub_structured_value(
                item, text_scrubber=text_scrubber, opaque_types=opaque_types
            )
            for item in value
        ]
    return value


__all__ = [
    "BEARER_RE",
    "CREDENTIAL_TOKEN_PATTERNS",
    "INVISIBLE_CONTROL_RE",
    "PEM_PRIVATE_KEY_RE",
    "SECRET_KEY_RE",
    "SENSITIVE_QUERY_KEYS",
    "URL_BASIC_AUTH_RE",
    "URL_RE",
    "scrub_secret_patterns",
    "scrub_secret_patterns_with_count",
    "scrub_structured_value",
    "scrub_url_secrets",
    "strip_invisible_control_chars",
]
