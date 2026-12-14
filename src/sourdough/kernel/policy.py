"""Pure deterministic policy, path protection, budget, and skill/check validators."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import posixpath
import re
import urllib.parse
from typing import TYPE_CHECKING, Final

import yaml

from sourdough.kernel.errors import ValidationError
from sourdough.kernel.ids import canonical_json_sha256
from sourdough.kernel.types import (
    ActionRisk,
    CompanyPolicy,
    ConnectorOperationRule,
    PolicyEvaluation,
    StandingCheckSpec,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

BUILTIN_PROTECTED_PATH_GLOBS: Final[tuple[str, ...]] = (
    "company.md",
    ".sourdough/**",
    "skills/learning/skill.md",
    "skills/verification/skill.md",
)

_MAX_CHECK_TIMEOUT_SECONDS: Final[int] = 900
_MAX_CHECKS_COUNT: Final[int] = 32
_ALLOWED_CHECK_KEYS: Final[frozenset[str]] = frozenset({"name", "command", "timeout_seconds"})
_SKILL_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_MAX_SKILL_SLUG_LEN: Final[int] = 64
_MAX_SKILL_DESC_LEN: Final[int] = 1024


class _NoAliasSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader subclass rejecting aliases to prevent anchor-expansion bombs."""

    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML aliases are forbidden in SKILL.md frontmatter.")
        return super().compose_node(parent, index)


def normalize_repo_path(raw_path: str) -> str:
    """Normalize a repository-relative POSIX path and reject traversal or absolute paths."""
    cleaned = raw_path.replace("\\", "/").strip()
    if not cleaned or cleaned.startswith("/") or "\x00" in cleaned:
        raise ValidationError("invalid_repo_path", f"Invalid repository path: {raw_path!r}")
    norm = posixpath.normpath(cleaned)
    if norm in {".", ".."} or norm.startswith("../"):
        raise ValidationError("invalid_repo_path", f"Path traversal rejected: {raw_path!r}")
    return norm


def _normalize_glob_segments(pattern: str) -> tuple[str, ...] | None:
    raw = pattern.replace("\\", "/").strip().lower()
    if not raw or "\x00" in raw:
        return None
    if raw.endswith("/"):
        raw = f"{raw}**"
    parts: list[str] = []
    for seg in raw.split("/"):
        if seg in {"", "."}:
            continue
        if seg == "..":
            return None
        if seg == "**" and parts and parts[-1] == "**":
            continue
        parts.append(seg)
    return tuple(parts) if parts else None


def _match_segments_dp(path_parts: Sequence[str], pat_parts: Sequence[str]) -> bool:
    n_path, n_pat = len(path_parts), len(pat_parts)
    dp = [False] * (n_pat + 1)
    dp[0] = True
    for j in range(1, n_pat + 1):
        if pat_parts[j - 1] == "**":
            dp[j] = dp[j - 1]
    for i in range(1, n_path + 1):
        nxt = [False] * (n_pat + 1)
        seg = path_parts[i - 1]
        for j in range(1, n_pat + 1):
            pat = pat_parts[j - 1]
            if pat == "**":
                nxt[j] = nxt[j - 1] or dp[j]
            elif fnmatch.fnmatchcase(seg, pat):
                nxt[j] = dp[j - 1]
        dp = nxt
    return dp[n_pat]


def _glob_matches_ci(normalized_path: str, pattern: str) -> bool:
    pat_parts = _normalize_glob_segments(pattern)
    if pat_parts is None:
        return False
    return _match_segments_dp(normalized_path.lower().split("/"), pat_parts)


def matches_any_glob(normalized_path: str, patterns: Sequence[str]) -> bool:
    """Return True when `normalized_path` matches at least one case-insensitive segment glob."""
    return any(_glob_matches_ci(normalized_path, pat) for pat in patterns)


def find_protected_paths(changed_paths: Sequence[str], policy: CompanyPolicy) -> tuple[str, ...]:
    """Return changed paths touching built-in or owner-configured protected globs."""
    all_globs = (*BUILTIN_PROTECTED_PATH_GLOBS, *policy.require_owner_approval_paths)
    return tuple(
        sorted(
            {
                norm
                for raw in changed_paths
                if matches_any_glob((norm := normalize_repo_path(raw)), all_globs)
            }
        )
    )


def find_unwritable_paths(
    changed_paths: Sequence[str], writable_path_globs: Sequence[str]
) -> tuple[str, ...]:
    """Return changed paths outside an agent's permitted `writable_path_globs`."""
    if not writable_path_globs:
        return ()
    return tuple(
        sorted(
            {
                norm
                for raw in changed_paths
                if not matches_any_glob((norm := normalize_repo_path(raw)), writable_path_globs)
            }
        )
    )


def find_peer_review_paths(changed_paths: Sequence[str], policy: CompanyPolicy) -> tuple[str, ...]:
    """Return non-protected changed paths requiring clean-room peer review."""
    if not policy.require_non_author_review_paths:
        return ()
    protected = set(find_protected_paths(changed_paths, policy))
    return tuple(
        sorted(
            {
                norm
                for raw in changed_paths
                if (norm := normalize_repo_path(raw)) not in protected
                and matches_any_glob(norm, policy.require_non_author_review_paths)
            }
        )
    )


def _extract_skill_dir_slug(path: str) -> str:
    parts = normalize_repo_path(path).split("/")
    if len(parts) != 3 or parts[0].lower() != "skills" or parts[2].lower() != "skill.md":
        raise ValidationError("invalid_skill_path", f"{path}: expected skills/<slug>/SKILL.md.")
    slug = parts[1]
    if not _SKILL_SLUG_RE.fullmatch(slug) or len(slug) > _MAX_SKILL_SLUG_LEN:
        raise ValidationError("invalid_skill_slug", f"{path}: invalid skill slug '{slug}'.")
    return slug


def validate_skill_frontmatter(path: str, content: str) -> tuple[str, str]:
    """Validate `agentskills.io` `SKILL.md` contract (slug, alias-free YAML, desc cap, body)."""
    dir_slug = _extract_skill_dir_slug(path)
    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(lines) < 3 or lines[0].rstrip(" \t") != "---":
        raise ValidationError("invalid_skill_frontmatter", f"{path}: missing YAML frontmatter.")
    end_idx = next((i for i in range(1, len(lines)) if lines[i].rstrip(" \t") == "---"), None)
    if end_idx is None:
        raise ValidationError("invalid_skill_frontmatter", f"{path}: unterminated frontmatter.")
    if not "\n".join(lines[end_idx + 1 :]).strip():
        raise ValidationError("invalid_skill_body", f"{path}: skill markdown body is empty.")
    try:
        parsed = yaml.load("\n".join(lines[1:end_idx]), Loader=_NoAliasSafeLoader)
    except yaml.YAMLError as exc:
        raise ValidationError("invalid_skill_frontmatter", f"{path}: invalid YAML.") from exc
    if not isinstance(parsed, dict):
        raise ValidationError("invalid_skill_frontmatter", f"{path}: frontmatter must be a map.")
    name, desc = parsed.get("name"), parsed.get("description")
    if not isinstance(name, str) or name != dir_slug:
        raise ValidationError("invalid_skill_name", f"{path}: name must match '{dir_slug}'.")
    if not isinstance(desc, str) or not (1 <= len(desc.strip()) <= _MAX_SKILL_DESC_LEN):
        raise ValidationError("invalid_skill_description", f"{path}: invalid description length.")
    return name, desc.strip()


def _parse_single_check(entry: object, index: int) -> StandingCheckSpec:
    if not isinstance(entry, dict):
        raise ValidationError("invalid_checks_config", f"Check #{index} must be an object.")
    unknown = set(entry) - _ALLOWED_CHECK_KEYS
    if unknown:
        raise ValidationError("invalid_checks_config", f"Check #{index} unknown keys: {unknown}.")
    name, cmd, timeout = entry.get("name"), entry.get("command"), entry.get("timeout_seconds", 120)
    if not isinstance(name, str) or not name.strip() or "\x00" in name:
        raise ValidationError("invalid_checks_config", f"Check #{index} missing valid name.")
    if not (
        isinstance(cmd, list)
        and cmd
        and all(isinstance(p, str) and p and "\x00" not in p for p in cmd)
        and cmd[0].strip()
    ):
        raise ValidationError("invalid_checks_config", f"Check {name!r} requires valid argv list.")
    if isinstance(timeout, bool) or not isinstance(timeout, int):
        raise ValidationError("invalid_checks_config", f"Check {name!r} timeout must be int.")
    if not (1 <= timeout <= _MAX_CHECK_TIMEOUT_SECONDS):
        raise ValidationError("invalid_checks_config", f"Check {name!r} timeout out of range.")
    return StandingCheckSpec(name=name.strip(), command=tuple(cmd), timeout_seconds=timeout)


def parse_checks_config(raw_json: str) -> tuple[StandingCheckSpec, ...]:
    """Strictly parse `.sourdough/checks.json`, failing closed on unknown keys or bad commands."""
    try:
        loaded = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValidationError("invalid_checks_config", "Malformed .sourdough/checks.json.") from exc
    if not isinstance(loaded, dict) or set(loaded) != {"checks"}:
        raise ValidationError("invalid_checks_config", ".sourdough/checks.json expects {'checks'}.")
    raw_checks = loaded["checks"]
    if not isinstance(raw_checks, list) or len(raw_checks) > _MAX_CHECKS_COUNT:
        raise ValidationError("invalid_checks_config", "Invalid or excessive checks list.")
    specs = tuple(_parse_single_check(item, idx) for idx, item in enumerate(raw_checks))
    if len({s.name for s in specs}) != len(specs):
        raise ValidationError("invalid_checks_config", "Duplicate check name in checks.json.")
    return specs


def _require_non_negative_int(value: object, code: str, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationError(code, f"{label} must be a non-negative integer.")
    return value


def evaluate_operating_budget(
    *,
    company_daily_spent_micros: int,
    company_monthly_spent_micros: int,
    agent_daily_spent_micros: int,
    agent_daily_budget_micros: int,
    policy: CompanyPolicy,
) -> PolicyEvaluation:
    """Verify exact-integer operating budget headroom before launching a new session."""
    if company_daily_spent_micros >= policy.daily_budget_micros:
        return PolicyEvaluation(
            allowed=False, code="company_daily_budget_exceeded", reason="Daily budget exhausted."
        )
    if company_monthly_spent_micros >= policy.monthly_budget_micros:
        return PolicyEvaluation(
            allowed=False,
            code="company_monthly_budget_exceeded",
            reason="Monthly budget exhausted.",
        )
    if agent_daily_spent_micros >= agent_daily_budget_micros:
        return PolicyEvaluation(
            allowed=False, code="agent_daily_budget_exceeded", reason="Agent daily budget cap."
        )
    return PolicyEvaluation(allowed=True)


def evaluate_external_action_policy(
    *,
    action_risk: ActionRisk,
    requires_approval: bool,
    amount_micros: int | None,
    monthly_financial_committed_micros: int,
    policy: CompanyPolicy,
) -> PolicyEvaluation:
    """Deterministically evaluate whether an outbound action dispatches or triggers a Human Stop."""
    if action_risk == "read":
        if requires_approval:
            return PolicyEvaluation(
                allowed=False,
                stop_kind="irreversible_external",
                code="external_read_approval_required",
                reason="Connector rule requires explicit founder authorization.",
            )
        return PolicyEvaluation(allowed=True)
    if action_risk == "external_write":
        if requires_approval:
            return PolicyEvaluation(
                allowed=False,
                stop_kind="irreversible_external",
                code="irreversible_external_stop",
                reason="External write requires explicit founder authorization.",
            )
        return PolicyEvaluation(allowed=True)
    if action_risk != "financial":
        raise ValidationError("invalid_action_risk", f"Unknown action_risk: {action_risk!r}")
    amount = _require_non_negative_int(amount_micros, "financial_amount_required", "amount_micros")
    committed = _require_non_negative_int(
        monthly_financial_committed_micros,
        "invalid_financial_committed",
        "monthly_financial_committed_micros",
    )
    if (
        requires_approval
        or amount > policy.financial_auto_approve_micros
        or committed + amount > policy.financial_monthly_limit_micros
    ):
        return PolicyEvaluation(
            allowed=False,
            stop_kind="financial_threshold",
            code="financial_threshold_stop",
            reason="Financial action exceeds autonomous approval ceiling.",
        )
    return PolicyEvaluation(allowed=True)


def _normalize_http_path_glob(raw_pattern: str) -> str:
    """Normalize a server-owned HTTP path glob preserving trailing-slash shape."""
    pat = raw_pattern.strip()
    if not pat.startswith("/") or "\x00" in pat or "\\" in pat or "/../" in f"{pat}/":
        raise ValidationError("invalid_http_path", f"Invalid HTTP path glob: {raw_pattern!r}")
    collapsed = posixpath.normpath(pat)
    while collapsed.startswith("//"):
        collapsed = collapsed[1:]
    base = "/" if collapsed in {"", "/"} else collapsed.rstrip("/")
    return f"{base}/" if (pat.endswith("/") and base != "/") else base


def normalize_http_path(raw_path: str) -> str:
    """Normalize an incoming HTTP request path preserving trailing-slash shape."""
    stripped = raw_path.split("#", 1)[0].split("?", 1)[0].strip()
    if not stripped.startswith("/") or "\x00" in stripped or "\\" in stripped:
        raise ValidationError("invalid_http_path", f"Invalid HTTP path: {raw_path!r}")
    decoded = urllib.parse.unquote(stripped)
    if "\x00" in decoded or "\\" in decoded or "/../" in f"{decoded}/":
        raise ValidationError("invalid_http_path", f"Path traversal rejected: {raw_path!r}")
    collapsed = posixpath.normpath(decoded)
    while collapsed.startswith("//"):
        collapsed = collapsed[1:]
    base = "/" if collapsed in {"", "/"} else collapsed.rstrip("/")
    return f"{base}/" if (decoded.endswith("/") and base != "/") else base


def _rule_matches_path(norm_path: str, stripped_path: str, rule: ConnectorOperationRule) -> bool:
    if not rule.path_globs:
        return True
    is_elevated = rule.action_risk != "read" or rule.requires_approval
    candidates = (norm_path, stripped_path) if is_elevated else (norm_path,)
    for raw_p in rule.path_globs:
        norm_p = _normalize_http_path_glob(raw_p)
        pats = (norm_p, "/" if norm_p == "/" else norm_p.rstrip("/")) if is_elevated else (norm_p,)
        if any(fnmatch.fnmatchcase(cand, pat) for cand in candidates for pat in pats):
            return True
    return False


def classify_connector_operation(
    *,
    connector_kind: str,
    rules: Sequence[ConnectorOperationRule],
    method: str,
    path: str,
    tool_name: str | None = None,
) -> tuple[ActionRisk, bool, str | None]:
    """Determine `(action_risk, requires_approval, amount_field)` from server-owned rules."""
    if connector_kind == "mcp":
        for rule in rules:
            if tool_name and tool_name in rule.tool_names:
                return rule.action_risk, rule.requires_approval, rule.amount_field
        return "external_write", True, None
    if connector_kind != "http":
        return "external_write", True, None
    upper_method = method.strip().upper()
    norm_path = normalize_http_path(path)
    stripped_path = "/" if norm_path == "/" else norm_path.rstrip("/")
    for rule in rules:
        if rule.tool_names or (not rule.methods and not rule.path_globs):
            continue
        method_ok = not rule.methods or upper_method in {m.strip().upper() for m in rule.methods}
        if method_ok and _rule_matches_path(norm_path, stripped_path, rule):
            return rule.action_risk, rule.requires_approval, rule.amount_field
    if upper_method in {"GET", "HEAD"}:
        return "read", False, None
    return "external_write", True, None


def compute_task_idempotency_key(task_id: str, connector_id: str, client_call_id: str) -> str:
    """Compute a cross-session task-scoped idempotency key for an outbound call."""
    return hashlib.sha256(f"{task_id}:{connector_id}:{client_call_id}".encode()).hexdigest()


def compute_proposal_payload_sha256(payload: Mapping[str, object]) -> str:
    """Compute canonical SHA-256 digest pinning a Proposal payload against stale approvals."""
    return canonical_json_sha256(dict(payload))
