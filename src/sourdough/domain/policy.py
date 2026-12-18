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
    WritePolicy,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

ALLOWED_HTTP_METHODS: Final[frozenset[str]] = frozenset(
    {"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"}
)
SAFE_READ_HTTP_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD", "OPTIONS"})
MAX_MCP_TOOL_NAME_CHARS: Final[int] = 128
_MULTI_SPACE_RE: Final[re.Pattern[str]] = re.compile(r"[ \t]{2,}")
_WEB_DOMAIN_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\Z"
)


_HEX_CHARS: Final[frozenset[str]] = frozenset("0123456789abcdef")


def normalize_dns_hostname(raw: str) -> str | None:
    """Return canonical lowercase DNS hostname, rejecting IPv4/IPv6/numeric-TLD/syntax junk."""
    if not raw or not raw.isascii() or raw != raw.strip() or ".." in raw or raw.startswith("."):
        return None
    host = raw.lower().removesuffix(".")
    if not host or len(host) > 253 or _WEB_DOMAIN_RE.fullmatch(host) is None:
        return None
    last = host.rsplit(".", 1)[-1]
    is_hex_last = last.startswith("0x") and len(last) > 2 and all(c in _HEX_CHARS for c in last[2:])
    return None if last.isdigit() or is_hex_last else host


def _validate_single_web_domain(item: object) -> str:
    if not isinstance(item, str):
        raise ValidationError("invalid_web_domain", "Web domain entries must be strings.")
    stripped = item.strip()
    if stripped == "*":
        return "*"
    candidate = stripped[2:] if stripped.startswith("*.") else stripped
    norm = normalize_dns_hostname(candidate)
    if norm is None:
        raise ValidationError(
            "invalid_web_domain",
            f"Invalid web domain {item!r}; use domains (e.g. 'sec.gov', '*.github.com') or '*'.",
        )
    return norm


def normalize_allowed_web_domains(raw: Sequence[str] | None) -> tuple[str, ...]:
    """Validate and canonicalize agent `allowed_web_domains` (`[]`, domain list, or `['*']`)."""
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)):
        raise ValidationError(
            "invalid_web_domain", "allowed_web_domains must be a sequence of domain strings."
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        norm = _validate_single_web_domain(item)
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return ("*",) if "*" in seen else tuple(cleaned)


def is_web_domain_allowed(hostname: str, allowed_domains: Sequence[str]) -> bool:
    """Return True iff DNS `hostname` matches `allowed_domains` (`*` or exact/subdomain suffix)."""
    if not allowed_domains:
        return False
    host = normalize_dns_hostname(hostname.strip())
    if host is None:
        return False
    return any(rule == "*" or host == rule or host.endswith(f".{rule}") for rule in allowed_domains)


def normalize_http_method(raw_method: str) -> str:
    """Validate and return a canonical uppercase ASCII HTTP method without whitespace tolerance."""
    if not isinstance(raw_method, str) or not raw_method or not raw_method.isascii():
        raise ValidationError("invalid_http_method", f"Unsupported HTTP method: {raw_method!r}")
    if raw_method != raw_method.strip():
        raise ValidationError("invalid_http_method", f"Unsupported HTTP method: {raw_method!r}")
    upper = raw_method.upper()
    if upper not in ALLOWED_HTTP_METHODS:
        raise ValidationError("invalid_http_method", f"Unsupported HTTP method: {raw_method!r}")
    return upper


def validate_mcp_tool_name(tool_name: str) -> str:
    """Validate an MCP tool name against whitespace, control/format chars, and length bounds."""
    if (
        not isinstance(tool_name, str)
        or not tool_name
        or len(tool_name) > MAX_MCP_TOOL_NAME_CHARS
        or tool_name != tool_name.strip()
        or any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in tool_name)
    ):
        preview = tool_name[:MAX_MCP_TOOL_NAME_CHARS] if isinstance(tool_name, str) else tool_name
        raise ValidationError("invalid_mcp_tool_name", f"Invalid MCP tool name: {preview!r}")
    return tool_name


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
    if is_mcp:
        clean_tool = validate_mcp_tool_name(path_or_tool)
        for rule in rules:
            if rule.tool_name in (clean_tool, "*"):
                return rule
        return None
    upper_method = normalize_http_method(method)
    norm_http_path = normalize_http_connector_path(path_or_tool)[0]
    for rule in rules:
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
    default_write_policy: WritePolicy = "approve",
) -> tuple[ActionRisk, bool]:
    """Classify an outbound HTTP/MCP call from `OperationRule`s + `default_write_policy`."""
    matched = match_external_operation_rule(method, path_or_tool, rules, is_mcp=is_mcp)
    if matched is not None:
        return matched.action_risk, matched.requires_approval
    if not is_mcp and normalize_http_method(method) in SAFE_READ_HTTP_METHODS:
        return "read", False
    return "external_write", default_write_policy == "approve"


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
