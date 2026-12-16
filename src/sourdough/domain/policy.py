"""Pure deterministic policy, path protection, budget, and skill/check validators."""

from __future__ import annotations

import fnmatch
import hashlib
import ipaddress
import posixpath
import re
import urllib.parse
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, Final, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator
from pydantic import ValidationError as PydanticValidationError

from sourdough.domain.errors import (
    ForbiddenError,
    PolicyDeniedError,
    ValidationError,
    format_pydantic_errors,
)
from sourdough.domain.ids import canonical_json_sha256
from sourdough.domain.types import (
    ActionRisk,
    AuthInjection,
    BasicAuth,
    BearerAuth,
    CompanyPolicy,
    ConnectorKind,
    ConnectorOperationRule,
    ConnectorRateLimitPolicy,
    HeaderAuth,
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
_SKILL_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_CLAIM_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,127}\Z")
_HOST_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_MAX_OWNED_PATHS: Final[int] = 64
_MAX_REVIEW_OBSERVATIONS: Final[int] = 32
_MAX_SKILL_SLUG_LEN: Final[int] = 64
_MAX_SKILL_DESC_LEN: Final[int] = 1024
FORBIDDEN_HTTP_PCT_TOKENS: Final[tuple[str, ...]] = (
    "%2f",
    "%5c",
    "%2e",
    "%25",
    "%3f",
    "%23",
    "%00",
    "%0d",
    "%0a",
)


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


def _normalize_glob_parts(pattern: str) -> list[str] | None:
    raw = pattern.replace("\\", "/").strip()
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
    return parts or None


def _glob_matches_ci(normalized_path: str, pattern: str) -> bool:
    parts = _normalize_glob_parts(pattern)
    if parts is None:
        return False
    path = PurePosixPath(normalized_path)
    if path.full_match("/".join(parts), case_sensitive=False):
        return True
    return (
        len(parts) > 1
        and parts[-1] == "**"
        and path.full_match("/".join(parts[:-1]), case_sensitive=False)
    )


def _glob_covers_subtree_ci(normalized_prefix: str, pattern: str) -> bool:
    parts = _normalize_glob_parts(pattern)
    if parts is None:
        return False
    is_recursive = parts[-1] == "**" or (len(parts) >= 2 and parts[-2] == "**" and parts[-1] == "*")
    return is_recursive and _glob_matches_ci(normalized_prefix, pattern)


def matches_any_glob(normalized_path: str, patterns: Sequence[str]) -> bool:
    """Return True when `normalized_path` matches at least one case-insensitive segment glob."""
    return any(_glob_matches_ci(normalized_path, pat) for pat in patterns)


def find_unwritable_owned_prefixes(
    owned_paths: Sequence[str], writable_path_globs: Sequence[str]
) -> tuple[str, ...]:
    """Return `owned_paths` prefixes not recursively covered by `writable_path_globs`."""
    if not writable_path_globs:
        return ()
    return tuple(
        sorted(
            {
                norm
                for raw in owned_paths
                if not any(
                    _glob_covers_subtree_ci((norm := normalize_repo_path(raw)), pat)
                    for pat in writable_path_globs
                )
            }
        )
    )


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


def normalize_claim_key(raw: str | None) -> str | None:
    """Normalize and validate an optional task deduplication `claim_key` (case-insensitive)."""
    if raw is None:
        return None
    clean = raw.strip().lower()
    if not clean or ".." in clean or not _CLAIM_KEY_RE.fullmatch(clean):
        raise ValidationError(
            "invalid_claim_key",
            "claim_key must be 1..128 ASCII chars ([a-z0-9._:/-]), starting with alphanumeric.",
        )
    return clean


def validate_owned_paths(raw_paths: Sequence[str] | None) -> tuple[str, ...]:
    """Validate concrete repo-relative path prefixes for exclusive task path leasing."""
    if raw_paths is None:
        return ()
    if isinstance(raw_paths, (str, bytes)):
        raise ValidationError("invalid_owned_paths", "owned_paths must be a sequence of paths.")
    seen_lower: set[str] = set()
    cleaned: list[str] = []
    for raw in raw_paths:
        if not isinstance(raw, str):
            raise ValidationError("invalid_owned_paths", "Each owned_path must be a string.")
        if any(ch in raw for ch in ("*", "?", "[")):
            raise ValidationError(
                "invalid_owned_paths",
                f"owned_paths must be exact path prefixes without wildcards: {raw!r}",
            )
        norm = normalize_repo_path(raw)
        key = norm.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            cleaned.append(norm)
    if len(cleaned) > _MAX_OWNED_PATHS:
        raise ValidationError(
            "invalid_owned_paths", f"owned_paths cannot exceed {_MAX_OWNED_PATHS} entries."
        )
    return tuple(sorted(cleaned, key=str.lower))


def path_prefix_covers(owner_prefix: str, target_path: str) -> bool:
    """Return True when normalized `owner_prefix` equals or is a directory ancestor of target."""
    owner = normalize_repo_path(owner_prefix).lower()
    target = normalize_repo_path(target_path).lower()
    return target == owner or target.startswith(f"{owner}/")


def paths_overlap(path_a: str, path_b: str) -> bool:
    """Return True when two normalized repo-relative path prefixes overlap on a segment boundary."""
    return path_prefix_covers(path_a, path_b) or path_prefix_covers(path_b, path_a)


def owned_paths_overlap(paths_a: Sequence[str], paths_b: Sequence[str]) -> tuple[str, str] | None:
    """Return first overlapping `(a, b)` prefix pair across two owned-path sets, or `None`."""
    for a in paths_a:
        for b in paths_b:
            if paths_overlap(a, b):
                return a, b
    return None


def find_paths_outside_owned(
    changed_paths: Sequence[str], owned_paths: Sequence[str]
) -> tuple[str, ...]:
    """Return changed paths falling outside a task's declared `owned_paths` (empty = unscoped)."""
    if not owned_paths:
        return ()
    norm_owned = tuple(normalize_repo_path(o).lower() for o in owned_paths)
    out: set[str] = set()
    for raw in changed_paths:
        norm = normalize_repo_path(raw)
        low = norm.lower()
        if not any(low == o or low.startswith(f"{o}/") for o in norm_owned):
            out.add(norm)
    return tuple(sorted(out))


def review_daily_limit_micros(policy: CompanyPolicy) -> int:
    """Compute exact integer daily review budget ceiling from `review_budget_cap_bps`."""
    return (policy.daily_budget_micros * policy.review_budget_cap_bps) // 10_000


def validate_review_observations(evidence: Mapping[str, object]) -> tuple[dict[str, str], ...]:
    """Validate non-empty symmetric `observations: [{source, excerpt}]` on review verdicts."""
    raw = evidence.get("observations")
    if not isinstance(raw, list) or not raw:
        raise ValidationError(
            "missing_verification_evidence",
            "Review findings require non-empty evidence.observations ([{source, excerpt}]).",
        )
    if len(raw) > _MAX_REVIEW_OBSERVATIONS:
        raise ValidationError(
            "missing_verification_evidence",
            f"evidence.observations cannot exceed {_MAX_REVIEW_OBSERVATIONS} entries.",
        )
    cleaned: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValidationError(
                "missing_verification_evidence",
                "Each review observation must be an object with non-blank source and excerpt.",
            )
        src = entry.get("source")
        exc = entry.get("excerpt")
        if (
            not isinstance(src, str)
            or not src.strip()
            or not isinstance(exc, str)
            or not exc.strip()
        ):
            raise ValidationError(
                "missing_verification_evidence",
                "Each review observation requires non-blank string 'source' and 'excerpt'.",
            )
        cleaned.append({"source": src.strip(), "excerpt": exc.strip()})
    return tuple(cleaned)


def find_paths_hitting_owned(
    changed_paths: Sequence[str], foreign_owned_paths: Sequence[str]
) -> tuple[str, ...]:
    """Return changed paths overlapping any foreign active task's exclusive `owned_paths`."""
    if not foreign_owned_paths:
        return ()
    norm_foreign = tuple(normalize_repo_path(o).lower() for o in foreign_owned_paths)
    hits: set[str] = set()
    for raw in changed_paths:
        norm = normalize_repo_path(raw)
        low = norm.lower()
        if any(
            low == o or low.startswith(f"{o}/") or o.startswith(f"{low}/") for o in norm_foreign
        ):
            hits.add(norm)
    return tuple(sorted(hits))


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


class _StandingCheckModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)

    name: str
    command: list[str] = Field(min_length=1)
    timeout_seconds: int = Field(default=120, ge=1, le=_MAX_CHECK_TIMEOUT_SECONDS)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Check name must be non-blank and NUL-free.")
        return value.strip()

    @field_validator("command")
    @classmethod
    def _clean_command(cls, value: list[str]) -> list[str]:
        if not value[0].strip() or any(not p or "\x00" in p for p in value):
            raise ValueError("Check command requires non-empty NUL-free argv entries.")
        return value


class _ChecksConfigModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)

    checks: list[_StandingCheckModel] = Field(max_length=_MAX_CHECKS_COUNT)


def parse_checks_config(raw_json: str) -> tuple[StandingCheckSpec, ...]:
    """Strictly parse `.sourdough/checks.json` via Pydantic v2, failing closed on bad entries."""
    try:
        parsed = _ChecksConfigModel.model_validate_json(raw_json)
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_checks_config",
            f"Invalid .sourdough/checks.json: {format_pydantic_errors(exc)}",
        ) from exc
    specs = tuple(
        StandingCheckSpec(name=c.name, command=tuple(c.command), timeout_seconds=c.timeout_seconds)
        for c in parsed.checks
    )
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


def parse_rate_limit_policy(raw: Mapping[str, object] | None) -> ConnectorRateLimitPolicy | None:
    """Parse optional connector `rate_limit_policy` mapping into a validated policy model."""
    if not raw:
        return None
    try:
        return ConnectorRateLimitPolicy.model_validate(dict(raw))
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_rate_limit_policy",
            f"Invalid rate_limit_policy: {format_pydantic_errors(exc)}",
        ) from exc


def rate_limit_bucket_key(epoch_seconds: int, window_seconds: int) -> str:
    """Compute canonical deterministic integer bucket key (`b<index>`) for a quota window."""
    if (
        isinstance(window_seconds, bool)
        or not isinstance(window_seconds, int)
        or window_seconds < 1
    ):
        raise ValidationError("invalid_rate_limit_policy", "window_seconds must be >= 1.")
    bucket = max(0, int(epoch_seconds)) // window_seconds
    return f"b{bucket}"


def evaluate_commons_quota(
    *,
    priority: int,
    window_calls: int,
    agent_window_calls: int,
    rate_limit: ConnectorRateLimitPolicy,
) -> PolicyEvaluation:
    """Deterministically enforce shared connector window cap, P1 reservation, and per-agent cap."""
    if isinstance(priority, bool) or not isinstance(priority, int) or priority not in {1, 2, 3}:
        raise ValidationError("invalid_priority", "Task priority must be 1, 2, or 3.")
    w_calls = _require_non_negative_int(window_calls, "invalid_quota_count", "window_calls")
    a_calls = _require_non_negative_int(
        agent_window_calls, "invalid_quota_count", "agent_window_calls"
    )
    if w_calls >= rate_limit.max_calls_total:
        return PolicyEvaluation(
            allowed=False,
            code="connector_rate_limit_exceeded",
            reason=(
                f"Connector window limit reached ({w_calls}/{rate_limit.max_calls_total} "
                f"calls in {rate_limit.window_seconds}s window)."
            ),
        )
    non_p1_cap = rate_limit.max_calls_total - rate_limit.p1_reserved_calls
    if priority != 1 and w_calls >= non_p1_cap:
        return PolicyEvaluation(
            allowed=False,
            code="commons_reserved_for_p1",
            reason=(
                f"Remaining {rate_limit.p1_reserved_calls} connector call(s) in this "
                f"{rate_limit.window_seconds}s window are reserved for priority=1 tasks."
            ),
        )
    if a_calls >= rate_limit.per_agent_max_calls:
        return PolicyEvaluation(
            allowed=False,
            code="agent_rate_limit_exceeded",
            reason=(
                f"Agent window quota reached ({a_calls}/{rate_limit.per_agent_max_calls} "
                f"calls in {rate_limit.window_seconds}s window)."
            ),
        )
    return PolicyEvaluation(allowed=True)


HEADER_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,64}\Z")
FRAMING_HEADERS: Final[frozenset[str]] = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "te",
        "upgrade",
        "trailer",
        "proxy-connection",
        "keep-alive",
        "expect",
        "accept-encoding",
    }
)


def has_ascii_ctl(text: str) -> bool:
    """Return True if `text` contains any ASCII control character."""
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def canonical_ascii_host(raw_host: str) -> str:
    """Canonicalize a hostname (IDNA ASCII) or IP literal, rejecting malformed/zone-ID inputs."""
    clean = raw_host.strip().lower()
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    else:
        clean = clean.removesuffix(".")
    if not clean or len(clean) > 253 or has_ascii_ctl(clean) or any(ch.isspace() for ch in clean):
        raise ValidationError("invalid_url", f"Invalid hostname: {raw_host!r}")
    if (addr := _parse_ip_literal(clean)) is not None:
        if isinstance(addr, ipaddress.IPv6Address) and addr.scope_id is not None:
            raise ValidationError("invalid_url", f"IPv6 zone ID rejected: {raw_host!r}")
        return str(addr)
    try:
        ascii_host = clean.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValidationError("invalid_url", f"Invalid IDN hostname: {raw_host!r}") from exc
    labels = ascii_host.split(".")
    if (
        not ascii_host
        or len(ascii_host) > 253
        or any(not _HOST_LABEL_RE.fullmatch(x) for x in labels)
    ):
        raise ValidationError("invalid_url", f"Malformed hostname: {raw_host!r}")
    return ascii_host


def parse_connector_base_url(base_url: str) -> tuple[str, str, int, str]:
    """Parse and validate a connector `base_url` into `(scheme, ascii_host, port, base_path)`."""
    if has_ascii_ctl(base_url):
        raise ValidationError("invalid_url", "Connector base_url contains control characters.")
    clean = base_url.strip()
    if any(ch.isspace() for ch in clean) or "?" in clean or "#" in clean:
        raise ValidationError("invalid_url", "Connector base_url must not contain spaces/?/#.")
    parsed = urllib.parse.urlsplit(clean)
    scheme = parsed.scheme.lower()
    if scheme not in {"https", "http"}:
        raise ForbiddenError("ssrf_scheme_denied", f"Outbound scheme '{scheme}' is forbidden.")
    if parsed.username is not None or parsed.password is not None:
        raise ForbiddenError("ssrf_userinfo_denied", "URL userinfo credentials are forbidden.")
    if not parsed.hostname:
        raise ValidationError("invalid_url", "Connector base_url must have a valid hostname.")
    host = canonical_ascii_host(parsed.hostname)
    try:
        raw_port = parsed.port
    except ValueError as exc:
        raise ValidationError("invalid_url", "Connector base_url has invalid port.") from exc
    if raw_port is not None and not (1 <= raw_port <= 65535):
        raise ValidationError("invalid_url", f"Connector base_url port out of range: {raw_port}.")
    port = raw_port if raw_port is not None else (443 if scheme == "https" else 80)
    raw_path = parsed.path
    base_path = "" if raw_path in {"", "/"} else normalize_http_path(raw_path)
    return scheme, host, port, base_path


def normalize_http_path_glob(raw_pattern: str) -> str:
    """Normalize a server-owned HTTP path glob preserving trailing-slash shape."""
    pat = raw_pattern.strip()
    if not pat.startswith("/") or has_ascii_ctl(pat) or "\\" in pat or "/../" in f"{pat}/":
        raise ValidationError("invalid_http_path", f"Invalid HTTP path glob: {raw_pattern!r}")
    if pat.endswith("/**"):
        pat = f"{pat[:-3].rstrip('/')}/*"
    collapsed = posixpath.normpath(pat)
    while collapsed.startswith("//"):
        collapsed = collapsed[1:]
    base = "/" if collapsed in {"", "/"} else collapsed.rstrip("/")
    return f"{base}/" if (pat.endswith("/") and base != "/") else base


def validate_http_allowlist(
    *,
    method: str,
    req_path: str,
    allowed_methods: Sequence[str],
    allowed_paths: Sequence[str],
) -> tuple[str, str, str]:
    """Validate `(method, req_path)` against allowlists -> `(METHOD, norm_path, query)`."""
    upper_method = method.strip().upper()
    if upper_method not in {m.strip().upper() for m in allowed_methods}:
        raise PolicyDeniedError("method_not_allowlisted", f"Method '{upper_method}' denied.")
    if (
        not req_path
        or has_ascii_ctl(req_path)
        or "#" in req_path
        or any(ch.isspace() for ch in req_path)
    ):
        raise ValidationError("invalid_http_path", "Request path contains forbidden chars.")
    raw_part, _, query = req_path.partition("?")
    norm_path = normalize_http_path(raw_part)
    if not any(
        fnmatch.fnmatchcase(norm_path, normalize_http_path_glob(p))
        for p in allowed_paths
        if p.strip()
    ):
        raise PolicyDeniedError("path_not_allowlisted", f"Path '{norm_path}' denied.")
    return upper_method, norm_path, query


def normalize_http_path(raw_path: str) -> str:
    """Normalize an incoming HTTP request path, rejecting traversal & encoded smuggling."""
    stripped = raw_path.split("#", 1)[0].split("?", 1)[0].strip()
    if not stripped.startswith("/") or "\x00" in stripped or "\\" in stripped:
        raise ValidationError("invalid_http_path", f"Invalid HTTP path: {raw_path!r}")
    low = stripped.lower()
    if any(tok in low for tok in FORBIDDEN_HTTP_PCT_TOKENS):
        raise ValidationError("invalid_http_path", f"Encoded path smuggling rejected: {raw_path!r}")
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
        norm_p = normalize_http_path_glob(raw_p)
        pats = (norm_p, "/" if norm_p == "/" else norm_p.rstrip("/")) if is_elevated else (norm_p,)
        if any(fnmatch.fnmatchcase(cand, pat) for cand in candidates for pat in pats):
            return True
    return False


def classify_connector_operation(
    *,
    connector_kind: ConnectorKind,
    rules: Sequence[ConnectorOperationRule],
    method: str,
    path: str,
    tool_name: str | None = None,
) -> tuple[ActionRisk, bool, str | None]:
    """Determine `(action_risk, requires_approval, amount_field)` from server-owned rules."""
    if connector_kind not in {"http", "mcp"}:
        return "external_write", True, None
    if connector_kind == "mcp":
        for rule in rules:
            if tool_name and (tool_name in rule.tool_names or "*" in rule.tool_names):
                return rule.action_risk, rule.requires_approval, rule.amount_field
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


class _BearerAuthModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)
    kind: Literal["bearer"]


class _BasicAuthModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)
    kind: Literal["basic"]
    username: str

    @field_validator("username")
    @classmethod
    def _check_username(cls, value: str) -> str:
        if not value.strip() or ":" in value or has_ascii_ctl(value):
            raise ValueError("Invalid Basic auth username.")
        return value


class _HeaderAuthModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)
    kind: Literal["header"]
    name: str
    prefix: str | None = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        clean = value.strip()
        if not HEADER_NAME_RE.fullmatch(clean) or clean.lower() in FRAMING_HEADERS:
            raise ValueError("Invalid or forbidden auth header name.")
        return clean

    @field_validator("prefix")
    @classmethod
    def _check_prefix(cls, value: str | None) -> str | None:
        if value is not None and (has_ascii_ctl(value) or not value.isascii()):
            raise ValueError("Auth header prefix must be printable ASCII.")
        return value


_AUTH_INJECTION_ADAPTER: Final[
    TypeAdapter[_BearerAuthModel | _BasicAuthModel | _HeaderAuthModel]
] = TypeAdapter(
    Annotated[_BearerAuthModel | _BasicAuthModel | _HeaderAuthModel, Field(discriminator="kind")]
)


def parse_auth_injection(raw: Mapping[str, object]) -> AuthInjection:
    """Parse and validate server-owned connector `auth_injection` into a closed domain union."""
    try:
        parsed = _AUTH_INJECTION_ADAPTER.validate_python(dict(raw))
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_auth_injection", f"Invalid auth_injection: {format_pydantic_errors(exc)}"
        ) from exc
    if isinstance(parsed, _BearerAuthModel):
        return BearerAuth()
    if isinstance(parsed, _BasicAuthModel):
        return BasicAuth(username=parsed.username)
    return HeaderAuth(name=parsed.name, prefix=parsed.prefix or "")


def auth_injection_to_dict(auth: AuthInjection) -> dict[str, object]:
    """Serialize a validated `AuthInjection` union into canonical JSON-ready dict form."""
    if isinstance(auth, BearerAuth):
        return {"kind": "bearer"}
    if isinstance(auth, BasicAuth):
        return {"kind": "basic", "username": auth.username}
    out: dict[str, object] = {"kind": "header", "name": auth.name}
    if auth.prefix:
        out["prefix"] = auth.prefix
    return out


def compute_task_idempotency_key(task_id: str, connector_id: str, client_call_id: str) -> str:
    """Compute a cross-session task-scoped idempotency key for an outbound call."""
    return hashlib.sha256(f"{task_id}:{connector_id}:{client_call_id}".encode()).hexdigest()


def compute_proposal_payload_sha256(payload: Mapping[str, object]) -> str:
    """Compute canonical SHA-256 digest pinning a Proposal payload against stale approvals."""
    return canonical_json_sha256(dict(payload))
