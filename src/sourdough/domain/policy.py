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
    BUILT_IN_PROTECTED_COMPANY_PATHS,
    HARNESS_SLUG_RE,
    MAX_AUDIT_ROUNDS,
    SLUG_RE,
    ActionRisk,
    CompanyPolicy,
    CompanyStatus,
    OperationRule,
    PresenceState,
    RunCapabilities,
    StopKind,
    TrustLevel,
    VerificationTier,
    WorkMode,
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


def normalize_scoped_glob(spec: str, *, default_workspace: str = "company") -> tuple[str, str]:
    """Parse `<workspace_slug>:<glob>` (supporting explicit `*:<glob>` cross-workspace opt-in)."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValidationError("invalid_path_glob", "Path glob cannot be blank.")
    raw = spec.strip()
    if ":" in raw:
        ws_raw, glob_raw = raw.split(":", 1)
        ws_clean = ws_raw.strip()
        ws_slug = "*" if ws_clean == "*" else validate_slug(ws_clean, label="workspace_slug")
    else:
        ws_slug = validate_slug(default_workspace, label="workspace_slug")
        glob_raw = raw
    cleaned = glob_raw.strip()
    if not cleaned or cleaned.startswith("/") or "\\" in cleaned or "\x00" in cleaned:
        raise ValidationError("invalid_path_glob", f"Unsafe path glob: {spec!r}")
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in {".", ".."} for p in parts):
        raise ValidationError("invalid_path_glob", f"Traversal in path glob: {spec!r}")
    return ws_slug, "/".join(parts)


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


def is_protected_path(workspace_slug: str, rel_path: str, policy: CompanyPolicy) -> bool:
    """Return True if `(workspace_slug, rel_path)` requires founder `authority_expansion` stop."""
    norm = normalize_repo_path(rel_path)
    # `.sourdough` / `.sourdough/**` (including standing checks) is protected across ALL workspaces.
    if norm.lower() == ".sourdough" or matches_path_glob(
        norm, ".sourdough/**", case_insensitive=True
    ):
        return True
    if workspace_slug == "company":
        for pat in BUILT_IN_PROTECTED_COMPANY_PATHS:
            if matches_path_glob(norm, pat, case_insensitive=True):
                return True
    for raw_rule in policy.require_owner_approval_paths:
        rule_ws, rule_glob = normalize_scoped_glob(raw_rule)
        if rule_ws in {"*", workspace_slug} and matches_path_glob(
            norm, rule_glob, case_insensitive=True
        ):
            return True
    return False


def is_audit_required_path(workspace_slug: str, rel_path: str, policy: CompanyPolicy) -> bool:
    """Return True if `(workspace_slug, rel_path)` triggers clean-room Tier-1 peer `audit`."""
    norm = normalize_repo_path(rel_path)
    for raw_rule in policy.audit_required_paths:
        rule_ws, rule_glob = normalize_scoped_glob(raw_rule)
        if rule_ws in {"*", workspace_slug} and matches_path_glob(
            norm, rule_glob, case_insensitive=True
        ):
            return True
    return False


def check_writable_paths(
    workspace_slug: str,
    changed_paths: Sequence[str],
    writable_globs: Sequence[str],
) -> tuple[str, ...]:
    """Return paths denied to an agent (`()` is fail-closed deny-all; `*:**` opts into all)."""
    normalized = tuple(normalize_repo_path(p) for p in changed_paths)
    if not writable_globs:
        return normalized
    parsed_rules = tuple(normalize_scoped_glob(g) for g in writable_globs)
    return tuple(
        norm
        for norm in normalized
        if not any(
            rule_ws in {"*", workspace_slug} and matches_path_glob(norm, rule_glob)
            for rule_ws, rule_glob in parsed_rules
        )
    )


def _intersect_connectors(
    base: Sequence[str] | None,
    narrow: Sequence[str] | None,
) -> tuple[str, ...] | None:
    if base is None:
        return tuple(narrow) if narrow is not None else None
    if narrow is None:
        return tuple(base)
    narrow_set = frozenset(narrow)
    return tuple(slug for slug in base if slug in narrow_set)


_CAPABILITY_BOOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "can_push_main",
        "can_write_external",
        "can_read_external",
        "can_post_work",
        "can_manage_triggers",
        "can_use_git_workspace",
    }
)
_ALLOWED_CAPABILITY_OVERRIDE_KEYS: Final[frozenset[str]] = _CAPABILITY_BOOL_KEYS | frozenset(
    {"allowed_connectors"}
)


def _validate_connector_slug_list(val: object) -> list[str]:
    if isinstance(val, (str, bytes)) or not isinstance(val, (list, tuple)):
        raise ValidationError(
            "invalid_capabilities", "Capability 'allowed_connectors' must be a list."
        )
    slugs: list[str] = []
    for item in val:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError(
                "invalid_capabilities",
                "Capability 'allowed_connectors' items must be non-empty strings.",
            )
        slugs.append(validate_slug(item.strip(), label="connector_slug"))
    return slugs


def validate_capability_overrides(raw: Mapping[str, object] | None) -> dict[str, object]:
    """Validate optional per-Work capability narrowing overrides (never elevates presets)."""
    if not raw:
        return {}
    out: dict[str, object] = {}
    for key, val in raw.items():
        if key not in _ALLOWED_CAPABILITY_OVERRIDE_KEYS:
            raise ValidationError("invalid_capabilities", f"Unsupported capability key: {key!r}.")
        if key in _CAPABILITY_BOOL_KEYS:
            if not isinstance(val, bool):
                raise ValidationError(
                    "invalid_capabilities", f"Capability {key!r} must be a boolean."
                )
            out[key] = val
        elif val is not None:
            out[key] = _validate_connector_slug_list(val)
    return out


def resolve_run_capabilities(
    mode: WorkMode,
    *,
    trust_level: TrustLevel = "founder",
    agent_allowed_connectors: Sequence[str] | None = None,
    overrides: Mapping[str, object] | Sequence[tuple[str, object]] | None = None,
) -> RunCapabilities:
    """Resolve composable `RunCapabilities` from preset mode + trust + narrowing overrides."""
    if mode == "audit":
        preset = RunCapabilities(
            can_push_main=False,
            can_write_external=False,
            can_read_external=True,
            can_post_work=False,
            can_manage_triggers=False,
            can_record_verdict=True,
            can_use_git_workspace=True,
            allowed_connectors=(
                tuple(agent_allowed_connectors) if agent_allowed_connectors is not None else None
            ),
        )
    elif mode == "isolated_research":
        preset = RunCapabilities(
            can_push_main=False,
            can_write_external=False,
            can_read_external=True,
            can_post_work=False,
            can_manage_triggers=False,
            can_record_verdict=False,
            can_use_git_workspace=False,
            allowed_connectors=(
                tuple(agent_allowed_connectors) if agent_allowed_connectors is not None else None
            ),
        )
    else:
        preset = RunCapabilities(
            can_push_main=True,
            can_write_external=True,
            can_read_external=True,
            can_post_work=True,
            can_manage_triggers=trust_level != "untrusted_external",
            can_record_verdict=False,
            can_use_git_workspace=True,
            allowed_connectors=(
                tuple(agent_allowed_connectors) if agent_allowed_connectors is not None else None
            ),
        )
    if not overrides:
        return preset
    ov_map = dict(overrides)
    raw_conns = ov_map.get("allowed_connectors")
    narrow_conns = (
        tuple(str(c) for c in raw_conns) if isinstance(raw_conns, (list, tuple)) else None
    )
    # Overrides may only narrow preset grants (logical AND for booleans, intersection for slugs).
    return RunCapabilities(
        can_push_main=preset.can_push_main and bool(ov_map.get("can_push_main", True)),
        can_write_external=(
            preset.can_write_external and bool(ov_map.get("can_write_external", True))
        ),
        can_read_external=preset.can_read_external and bool(ov_map.get("can_read_external", True)),
        can_post_work=preset.can_post_work and bool(ov_map.get("can_post_work", True)),
        can_manage_triggers=(
            preset.can_manage_triggers and bool(ov_map.get("can_manage_triggers", True))
        ),
        can_record_verdict=preset.can_record_verdict,
        can_use_git_workspace=(
            preset.can_use_git_workspace and bool(ov_map.get("can_use_git_workspace", True))
        ),
        allowed_connectors=_intersect_connectors(preset.allowed_connectors, narrow_conns),
    )


def _extract_connector_tuple(raw: object) -> tuple[str, ...] | None:
    if isinstance(raw, (list, tuple)):
        return tuple(str(item) for item in raw)
    return None


def narrow_child_capability_overrides(
    parent_caps: RunCapabilities,
    *,
    parent_work_overrides: Sequence[tuple[str, object]] = (),
    requested: Mapping[str, object] | None = None,
    same_agent_or_open: bool = True,
) -> dict[str, object] | None:
    """Inherit narrowed `parent_caps` and intersect with optional requested child overrides."""
    validated_req = validate_capability_overrides(requested)
    parent_ov = dict(parent_work_overrides)
    out: dict[str, object] = {}
    for key in sorted(_CAPABILITY_BOOL_KEYS):
        if not bool(getattr(parent_caps, key)):
            out[key] = False
        elif isinstance(validated_req.get(key), bool):
            out[key] = validated_req[key]
    parent_conns: Sequence[str] | None = (
        parent_caps.allowed_connectors
        if same_agent_or_open
        else _extract_connector_tuple(parent_ov.get("allowed_connectors"))
    )
    req_conns = _extract_connector_tuple(validated_req.get("allowed_connectors"))
    merged_conns = _intersect_connectors(parent_conns, req_conns)
    if merged_conns is not None:
        out["allowed_connectors"] = list(merged_conns)
    return out or None


def classify_changeset_tier(
    workspace_slug: str,
    changed_paths: Sequence[str],
    policy: CompanyPolicy,
    *,
    has_distinct_peer: bool,
    audit_rounds: int,
) -> VerificationTier:
    """Classify a verified changeset into Tier-0 auto, Tier-1 peer audit, or Tier-2 proposal."""
    if any(is_protected_path(workspace_slug, p, policy) for p in changed_paths):
        return "tier2_proposal"
    needs_audit = any(is_audit_required_path(workspace_slug, p, policy) for p in changed_paths)
    if not needs_audit:
        return "tier0_auto"
    if not has_distinct_peer or audit_rounds >= MAX_AUDIT_ROUNDS:
        return "tier2_proposal"
    return "tier1_audit"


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
