"""Pure deterministic policy, scope, path, risk, and MCP security evaluation."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import unicodedata
import urllib.parse
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.domain.types import (
    HARNESS_SLUG_RE,
    SLUG_RE,
    ActionRisk,
    CompanyPolicy,
    CompanyStatus,
    OperationRule,
    PresenceState,
    StopKind,
    TrustLevel,
    WorkOrigin,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_SAFE_READ_HTTP_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD", "OPTIONS"})
_MULTI_SPACE_RE: Final[re.Pattern[str]] = re.compile(r"[ \t]{2,}")


def validate_slug(value: str, *, label: str = "slug") -> str:
    """Validate and return a canonical lowercase slug (`^[a-z][a-z0-9_-]{0,63}$`)."""
    if not isinstance(value, str) or SLUG_RE.fullmatch(value) is None:
        raise ValidationError(f"invalid_{label}", f"Invalid {label}: {value!r}")
    return value


def validate_harness_slug(value: str) -> str:
    """Validate an open harness driver slug (`^[a-z][a-z0-9_-]{0,31}$`)."""
    if not isinstance(value, str) or HARNESS_SLUG_RE.fullmatch(value) is None:
        raise ValidationError("invalid_harness", f"Invalid harness slug: {value!r}")
    return value


def check_origin_trust_invariant(origin: WorkOrigin, trust_level: TrustLevel) -> None:
    """Enforce exact equivalence: `origin == 'signal'` iff `trust_level == 'untrusted_external'`."""
    is_signal = origin == "signal"
    is_untrusted = trust_level == "untrusted_external"
    if is_signal != is_untrusted:
        raise ValidationError(
            "invalid_origin_trust",
            f"origin={origin!r} incompatible with trust_level={trust_level!r}.",
        )


def normalize_repo_path(raw: str) -> str:
    """Normalize a repository-relative POSIX path, rejecting traversal and `.git` paths."""
    if not isinstance(raw, str) or not raw or "\x00" in raw or "\\" in raw:
        raise ValidationError("invalid_path", f"Unsafe repository path: {raw!r}")
    stripped = raw.strip()
    if stripped.startswith("/") or any(ord(ch) < 32 for ch in stripped):
        raise ValidationError("invalid_path", f"Absolute or control-char path rejected: {raw!r}")
    norm = posixpath.normpath(stripped)
    if norm in {"", "."} or norm == ".." or norm.startswith("../"):
        raise ValidationError("invalid_path", f"Path escapes repository root: {raw!r}")
    parts_lower = [part.lower() for part in norm.split("/")]
    if any(part in {".git", ".gitmodules"} for part in parts_lower):
        raise ForbiddenError("git_metadata_forbidden", f"Path targets Git metadata: {raw!r}")
    return norm


def _glob_to_regex(pattern: str, *, case_insensitive: bool) -> re.Pattern[str]:
    """Compile a POSIX `**` / `*` / `?` path glob into an anchored regular expression."""
    out: list[str] = ["^"]
    idx = 0
    length = len(pattern)
    while idx < length:
        if pattern[idx : idx + 3] == "**/":
            out.append("(?:.+/)?")
            idx += 3
        elif pattern[idx : idx + 2] == "**":
            out.append(".*")
            idx += 2
        elif pattern[idx] == "*":
            out.append("[^/]*")
            idx += 1
        elif pattern[idx] == "?":
            out.append("[^/]")
            idx += 1
        else:
            out.append(re.escape(pattern[idx]))
            idx += 1
    out.append(r"\Z")
    flags = re.IGNORECASE if case_insensitive else 0
    return re.compile("".join(out), flags)


def matches_path_glob(path: str, pattern: str, *, case_insensitive: bool = False) -> bool:
    """Return True if normalized `path` matches POSIX glob `pattern` (`**`, `*`, `?`)."""
    compiled = _glob_to_regex(pattern, case_insensitive=case_insensitive)
    return compiled.fullmatch(path) is not None


def is_connector_allowed_for_agent(
    connector_slug: str,
    allowed_connectors: Sequence[str] | None,
) -> bool:
    """Check `agents.allowed_connectors`: `None` = all enabled; `()` = none; explicit list."""
    if allowed_connectors is None:
        return True
    return connector_slug in allowed_connectors


def normalize_http_connector_path(raw_path: str) -> tuple[str, str]:
    """Validate and canonicalize an outbound HTTP connector relative path and query.

    Rejects scheme/host overrides, fragments, backslashes, control chars/DEL, dot-segments
    (`.` / `..`), double slashes, and decoded `?`/`#`/`%` so classification and HTTP dispatch
    always operate on the identical canonical path.
    """
    if (
        not isinstance(raw_path, str)
        or not raw_path.startswith("/")
        or raw_path.startswith("//")
        or "\\" in raw_path
        or "#" in raw_path
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path)
    ):
        raise ValidationError("invalid_path", f"Unsafe connector path: {raw_path!r}")
    split_rel = urllib.parse.urlsplit(raw_path)
    if split_rel.scheme or split_rel.netloc or split_rel.fragment or "://" in split_rel.path:
        raise ValidationError("invalid_path", f"Connector path must be relative: {raw_path!r}")
    unquoted = urllib.parse.unquote(split_rel.path)
    if (
        not unquoted.startswith("/")
        or "\\" in unquoted
        or "://" in unquoted
        or any(ch in unquoted for ch in ("?", "#", "%"))
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in unquoted)
    ):
        raise ValidationError("invalid_path", f"Unsafe decoded connector path: {raw_path!r}")
    for candidate in (split_rel.path, unquoted):
        if "//" in candidate:
            raise ValidationError(
                "invalid_path", f"Empty segment '//' rejected in connector path: {raw_path!r}"
            )
        segs = candidate.split("/")[1:]
        if any(seg in {".", ".."} for seg in segs):
            raise ValidationError(
                "invalid_path", f"Dot-segment traversal rejected in connector path: {raw_path!r}"
            )
    return unquoted, split_rel.query


def _http_prefix_matches(norm_path: str, path_prefix: str) -> bool:
    if path_prefix == "/":
        return norm_path.startswith("/")
    clean_pref = path_prefix.rstrip("/")
    return norm_path == clean_pref or norm_path.startswith(clean_pref + "/")


def match_external_operation_rule(
    method: str,
    path_or_tool: str,
    rules: Sequence[OperationRule],
    *,
    is_mcp: bool,
) -> OperationRule | None:
    """Return the first matching server-owned `OperationRule`, or `None` if no rule matches."""
    upper_method = method.upper()
    norm_http_path = "" if is_mcp else normalize_http_connector_path(path_or_tool)[0]
    for rule in rules:
        if is_mcp:
            if rule.tool_name in (path_or_tool, "*"):
                return rule
            continue
        method_ok = not rule.methods or upper_method in tuple(m.upper() for m in rule.methods)
        prefix_ok = rule.path_prefix is None or _http_prefix_matches(
            norm_http_path, rule.path_prefix
        )
        if method_ok and prefix_ok:
            return rule
    return None


def extract_json_pointer_micros(payload: object, pointer: str) -> int:
    """Evaluate an RFC 6901 JSON Pointer on `payload` and return a non-negative integer amount."""
    if not pointer or not pointer.startswith("/"):
        raise ValidationError(
            "invalid_amount_pointer",
            f"OperationRule amount_json_pointer must start with '/': {pointer!r}",
        )
    cur: object = payload
    for raw_seg in pointer.split("/")[1:]:
        seg = raw_seg.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict):
            if seg not in cur:
                raise ValidationError(
                    "missing_amount_field",
                    f"JSON pointer {pointer!r} missing segment {seg!r} in request payload.",
                )
            cur = cur[seg]
        elif isinstance(cur, list):
            if not seg.isdigit():
                raise ValidationError(
                    "invalid_amount_pointer",
                    f"JSON pointer {pointer!r} non-numeric list index {seg!r}.",
                )
            idx = int(seg)
            if idx < 0 or idx >= len(cur):
                raise ValidationError(
                    "missing_amount_field",
                    f"JSON pointer {pointer!r} index {idx} out of range.",
                )
            cur = cur[idx]
        else:
            raise ValidationError(
                "missing_amount_field",
                f"JSON pointer {pointer!r} cannot traverse scalar payload.",
            )
    if not isinstance(cur, int) or isinstance(cur, bool) or cur < 0:
        raise ValidationError(
            "invalid_amount_value",
            f"JSON pointer {pointer!r} must resolve to a non-negative integer amount.",
        )
    return cur


def classify_external_operation(
    method: str,
    path_or_tool: str,
    rules: Sequence[OperationRule],
    *,
    is_mcp: bool,
) -> tuple[ActionRisk, bool]:
    """Classify an outbound HTTP/MCP call strictly from server-owned `OperationRule`s."""
    matched = match_external_operation_rule(method, path_or_tool, rules, is_mcp=is_mcp)
    if matched is not None:
        return matched.action_risk, matched.requires_approval
    if not is_mcp and method.upper() in _SAFE_READ_HTTP_METHODS:
        return "read", False
    return "external_write", True


def evaluate_financial_stop(
    *,
    action_risk: ActionRisk,
    requires_approval: bool,
    amount_micros: int | None,
    monthly_committed_micros: int,
    policy: CompanyPolicy,
) -> StopKind | None:
    """Return the Human Stop kind if an outbound action must be held for founder approval."""
    if action_risk == "read":
        return None
    if action_risk == "financial":
        if amount_micros is None or amount_micros < 0:
            raise ValidationError(
                "missing_amount_micros",
                "Financial actions require explicit non-negative integer amount_micros.",
            )
        if requires_approval:
            return "financial_threshold"
        if amount_micros > policy.financial_auto_approve_micros:
            return "financial_threshold"
        if monthly_committed_micros + amount_micros > policy.financial_monthly_limit_micros:
            return "financial_threshold"
        return None
    return "irreversible_external" if requires_approval else None


def compute_presence(
    *,
    company_status: CompanyStatus,
    pending_proposals: int,
    running_work: int,
) -> PresenceState:
    """Compute canonical Presence strictly in precedence `waiting_on_you > working > quiet`."""
    if company_status == "paused" or pending_proposals > 0:
        return "waiting_on_you"
    if running_work > 0:
        return "working"
    return "quiet"


def canonical_json_sha256(payload: object) -> str:
    """Compute a deterministic SHA-256 hex digest of a canonical JSON payload."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def sanitize_tool_description(raw: str, *, max_chars: int = 1024) -> str:
    """Strip control/format characters and bound length to mitigate MCP tool poisoning."""
    cleaned_chars: list[str] = []
    for ch in raw:
        if ch in ("\n", "\t", " "):
            cleaned_chars.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat.startswith("C"):
            continue
        cleaned_chars.append(ch)
    collapsed = _MULTI_SPACE_RE.sub(" ", "".join(cleaned_chars)).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."


def compute_mcp_tools_sha256(tools: Sequence[Mapping[str, object]]) -> str:
    """Compute a canonical SHA-256 fingerprint over MCP tool definitions for rug-pull pinning."""
    canonical_list = sorted(
        (
            {
                "name": str(t.get("name", "")),
                "description": str(t.get("description", "")),
                "inputSchema": t.get("inputSchema", {}),
            }
            for t in tools
        ),
        key=lambda item: str(item["name"]),
    )
    return canonical_json_sha256(canonical_list)
