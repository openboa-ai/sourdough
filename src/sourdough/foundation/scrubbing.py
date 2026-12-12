"""Centralized synchronous and streaming sliding-window secret scrubber."""

from __future__ import annotations

import base64
import json
import re
import urllib.parse
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterable

REDACTED_TOKEN: Final[str] = "[REDACTED:secret]"
_REDACTED_BYTES: Final[bytes] = REDACTED_TOKEN.encode("ascii")

_PEM_BEGIN_RE: Final[re.Pattern[str]] = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
)
_PEM_END_RE: Final[re.Pattern[str]] = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")

_STATIC_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    # Complete and truncated PEM / PGP private key blocks
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?"
        r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
    ),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*"),
    # Authorization headers (HTTP, JSON, key=value) and standalone Bearer/Basic tokens
    re.compile(
        r"(?i)\b(authorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)[^\s\"',;}{]+"
    ),
    re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9\-._~+/]{12,}=*"),
    re.compile(r"(?i)\b(basic\s+)[A-Za-z0-9+/]{12,}={0,2}"),
    # Well-known provider API key prefixes
    re.compile(r"\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{28,}\b"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{16,}\b"),
    # Signed URL / credential query parameters (raw and HTML-escaped &amp;)
    re.compile(
        r"(?i)((?:[?&]|&amp;)(?:api_key|apikey|token|access_token|secret|signature|sig|"
        r"x-amz-signature|x-amz-security-token|x-amz-credential)=)[^&\s\"'<]+"
    ),
)

_MIN_DYNAMIC_SECRET_LEN: Final[int] = 6
_PCT_HEX_RE: Final[re.Pattern[str]] = re.compile(r"%[0-9A-F]{2}")
_TRAILING_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9\-._~+/=]{1,512}\Z")
_MAX_STREAM_HOLD_CHARS: Final[int] = 512


def _add_percent_variants(variants: set[str], encoded: str, original: str) -> None:
    if encoded != original:
        variants.add(encoded)
        lowered = _PCT_HEX_RE.sub(lambda m: m.group(0).lower(), encoded)
        if lowered != encoded:
            variants.add(lowered)


def _expand_variants(secret: str) -> tuple[str, ...]:
    """Generate raw, URL-encoded, JSON-escaped, Base64, and Base64URL variants of a secret."""
    if len(secret) < _MIN_DYNAMIC_SECRET_LEN:
        return ()
    variants: set[str] = {secret}
    _add_percent_variants(variants, urllib.parse.quote(secret, safe=""), secret)
    _add_percent_variants(variants, urllib.parse.quote(secret, safe="/"), secret)
    _add_percent_variants(variants, urllib.parse.quote_plus(secret), secret)
    for ensure_ascii in (True, False):
        escaped = json.dumps(secret, ensure_ascii=ensure_ascii)[1:-1]
        if escaped != secret:
            variants.add(escaped)
        if "/" in escaped:
            variants.add(escaped.replace("/", r"\/"))
    raw_bytes = secret.encode("utf-8")
    for encoder in (base64.b64encode, base64.urlsafe_b64encode):
        encoded = encoder(raw_bytes).decode("ascii")
        if len(encoded) >= 8:
            variants.add(encoded)
            unpadded = encoded.rstrip("=")
            if len(unpadded) >= 8:
                variants.add(unpadded)
    # Longer strings first so substrings never leave partial fragments behind.
    return tuple(sorted(variants, key=len, reverse=True))


class SecretScrubber:
    """Synchronous scrubber redacting registered secrets and static credential patterns."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        """Initialize scrubber with an optional initial set of secret values."""
        self._raw_secrets: set[str] = set()
        self._variants: tuple[str, ...] = ()
        self._variant_bytes: tuple[bytes, ...] = ()
        for item in secrets:
            self.register(item)

    def _add_literals(self, literals: Iterable[str]) -> None:
        merged: set[str] = set(self._variants)
        for item in literals:
            if len(item) >= _MIN_DYNAMIC_SECRET_LEN:
                merged.add(item)
        self._variants = tuple(sorted(merged, key=len, reverse=True))
        self._variant_bytes = tuple(v.encode("utf-8") for v in self._variants)

    def register(self, secret: str) -> None:
        """Register an injected plaintext secret and all encoded forms."""
        if len(secret) < _MIN_DYNAMIC_SECRET_LEN or secret in self._raw_secrets:
            return
        self._raw_secrets.add(secret)
        self._add_literals(_expand_variants(secret))

    def register_basic_auth(self, username: str, password: str) -> None:
        """Register raw credentials and padded/unpadded Base64 & Base64URL Basic forms."""
        self.register(password)
        if username:
            self.register(username)
        combined = f"{username}:{password}"
        self.register(combined)
        raw = combined.encode("utf-8")
        extras: list[str] = []
        for encoder in (base64.b64encode, base64.urlsafe_b64encode):
            encoded = encoder(raw).decode("ascii")
            extras.append(encoded)
            extras.append(encoded.rstrip("="))
        self._add_literals(extras)

    @property
    def max_variant_length(self) -> int:
        """Return maximum length of any registered secret variant (for stream overlap)."""
        return len(self._variants[0]) if self._variants else 0

    def scrub_text(self, text: str) -> str:
        """Scrub all registered dynamic secrets and static credential patterns from `text`."""
        if not text:
            return text
        out = text
        for variant in self._variants:
            if variant in out:
                out = out.replace(variant, REDACTED_TOKEN)
        for pattern in _STATIC_PATTERNS:
            if pattern.groups:
                out = pattern.sub(rf"\g<1>{REDACTED_TOKEN}", out)
            else:
                out = pattern.sub(REDACTED_TOKEN, out)
        return out

    def scrub_bytes(self, data: bytes) -> bytes:
        """Scrub UTF-8 text payloads; also scrub registered byte variants in non-UTF-8 payloads."""
        try:
            decoded = data.decode("utf-8")
        except UnicodeDecodeError:
            out = data
            for variant_b in self._variant_bytes:
                if variant_b in out:
                    out = out.replace(variant_b, _REDACTED_BYTES)
            return out
        scrubbed = self.scrub_text(decoded)
        return data if scrubbed == decoded else scrubbed.encode("utf-8")

    def adjust_stream_boundary(self, text: str, boundary: int) -> int:
        """Retract `boundary` before any dynamic or static secret match that straddles it."""
        adjusted = boundary
        while adjusted > 0:
            prev = adjusted
            for variant in self._variants:
                vlen = len(variant)
                search_start = max(0, adjusted - vlen + 1)
                search_end = min(len(text), adjusted + vlen - 1)
                pos = text.find(variant, search_start, search_end)
                while pos != -1 and pos < adjusted:
                    if pos + vlen > adjusted:
                        adjusted = pos
                        break
                    pos = text.find(variant, pos + 1, search_end)
            for pattern in _STATIC_PATTERNS:
                for match in pattern.finditer(text):
                    if match.start() < adjusted < match.end():
                        adjusted = match.start()
                        break
            if adjusted == prev:
                break
        return adjusted

    def create_stream_scrubber(self, *, min_overlap: int = 128) -> StreamingScrubber:
        """Create a bounded sliding-window streaming scrubber for SSE/token chunks."""
        overlap = max(min_overlap, self.max_variant_length)
        return StreamingScrubber(self, overlap_chars=overlap)


class StreamingScrubber:
    """Sliding-window stream scrubber ensuring split dynamic/static/PEM secrets never leak."""

    def __init__(self, scrubber: SecretScrubber, *, overlap_chars: int = 128) -> None:
        """Initialize stream scrubber with a dynamic tail overlap buffer."""
        self._scrubber = scrubber
        self._min_overlap = max(32, overlap_chars)
        self._buffer = ""
        self._in_pem = False

    def _effective_overlap(self) -> int:
        return max(self._min_overlap, self._scrubber.max_variant_length)

    def _handle_pem_state(self, text: str) -> tuple[str, str]:
        """Consume bytes while inside an open PEM private key block without leaking."""
        end_match = _PEM_END_RE.search(text)
        if end_match is not None:
            self._in_pem = False
            return REDACTED_TOKEN, text[end_match.end() :]
        # Keep only enough tail to recognize a split `-----END ... PRIVATE KEY-----` marker.
        tail = text[-96:] if len(text) > 96 else text
        self._buffer = tail
        return "", ""

    def _drain_pem_blocks(self, working: str) -> tuple[list[str], str | None]:
        """Scrub complete PEM blocks or enter fail-closed PEM hold mode."""
        parts: list[str] = []
        if self._in_pem:
            prefix, remainder = self._handle_pem_state(working)
            if prefix:
                parts.append(prefix)
            if not remainder:
                return parts, None
            working = remainder

        begin_match = _PEM_BEGIN_RE.search(working)
        while begin_match is not None:
            before = working[: begin_match.start()]
            if before:
                parts.append(self._scrubber.scrub_text(before))
            after_begin = working[begin_match.start() :]
            end_match = _PEM_END_RE.search(after_begin)
            if end_match is None:
                self._in_pem = True
                self._buffer = after_begin[-96:] if len(after_begin) > 96 else after_begin
                return parts, None
            parts.append(REDACTED_TOKEN)
            working = after_begin[end_match.end() :]
            begin_match = _PEM_BEGIN_RE.search(working)
        return parts, working

    def feed(self, chunk: str) -> str:
        """Ingest one streaming chunk and emit only the provably complete scrubbed prefix."""
        if not chunk:
            return ""
        working = self._buffer + chunk
        self._buffer = ""
        emitted_parts, remaining = self._drain_pem_blocks(working)
        if remaining is None:
            return "".join(emitted_parts)

        overlap = self._effective_overlap()
        if len(remaining) <= overlap:
            self._buffer = remaining
            return "".join(emitted_parts)

        emit_end = len(remaining) - overlap
        # Avoid cutting an active credential token (e.g. split `sk-ant-...` or `Bearer ...`).
        trailing_match = _TRAILING_TOKEN_RE.search(
            remaining, max(0, emit_end - _MAX_STREAM_HOLD_CHARS)
        )
        if trailing_match is not None and trailing_match.start() < emit_end:
            emit_end = max(0, trailing_match.start())
        emit_end = self._scrubber.adjust_stream_boundary(remaining, emit_end)
        if emit_end == 0:
            self._buffer = remaining
            return "".join(emitted_parts)

        emitted_parts.append(self._scrubber.scrub_text(remaining[:emit_end]))
        self._buffer = remaining[emit_end:]
        return "".join(emitted_parts)

    def flush(self) -> str:
        """Scrub and flush any remaining buffered tail at end of stream."""
        if self._in_pem:
            self._in_pem = False
            self._buffer = ""
            return REDACTED_TOKEN
        if not self._buffer:
            return ""
        out = self._scrubber.scrub_text(self._buffer)
        self._buffer = ""
        return out
