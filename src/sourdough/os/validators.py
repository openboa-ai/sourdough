"""Pure L2 validation, policy parsing, cron schedule checks, and JSON secret-scrub helpers."""

from __future__ import annotations

import ipaddress
import itertools
import json
import re
from collections.abc import Mapping
from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Final

from sourdough.kernel.clock import parse_utc
from sourdough.kernel.errors import InvariantError, ValidationError
from sourdough.kernel.ids import SLUG_PATTERN
from sourdough.kernel.policy import normalize_http_path
from sourdough.kernel.types import CompanyPolicy

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.boundary.secrets import SecretScrubber

_ALLOWED_POLICY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "daily_budget_micros",
        "monthly_budget_micros",
        "financial_auto_approve_micros",
        "financial_monthly_limit_micros",
        "max_concurrent_sessions",
        "session_timeout_seconds",
        "max_submit_attempts_per_session",
        "max_children_per_task",
        "max_failure_retries",
        "max_triggers_per_agent",
        "min_trigger_interval_seconds",
        "allow_agent_precheck_cmds",
        "require_owner_approval_paths",
        "require_non_author_review_paths",
    }
)
VALID_HARNESSES: Final[frozenset[str]] = frozenset({"codex", "claude", "gemini", "scripted"})
VALID_AGENT_STATUSES: Final[frozenset[str]] = frozenset({"active", "paused", "retired"})
VALID_SECRET_SCOPES: Final[frozenset[str]] = frozenset({"connector", "llm_provider"})
VALID_CONNECTOR_KINDS: Final[frozenset[str]] = frozenset({"http", "mcp"})
VALID_TRIGGER_KINDS: Final[frozenset[str]] = frozenset({"cron", "timer"})
VALID_FINDING_STATUSES: Final[frozenset[str]] = frozenset({"open", "acknowledged", "dismissed"})
VALID_FINDING_SEVERITIES: Final[frozenset[str]] = frozenset({"info", "warning", "critical"})
_VALID_ACTION_RISKS: Final[frozenset[str]] = frozenset({"read", "external_write", "financial"})
_ALLOWED_RULE_KEYS: Final[frozenset[str]] = frozenset(
    {"action_risk", "requires_approval", "methods", "path_globs", "tool_names", "amount_field"}
)
HTTP_METHOD_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{2,16}\Z")
_HEADER_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,64}\Z")
_HOST_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def has_ctl(text: str) -> bool:
    """Return True if `text` contains any ASCII control character."""
    return any(ord(c) < 32 or ord(c) == 127 for c in text)


def scrub_json_value(scrubber: SecretScrubber, value: object) -> object:
    """Recursively scrub all strings and dict keys BEFORE JSON serialization."""
    if isinstance(value, str):
        return scrubber.scrub_text(value)
    if isinstance(value, dict):
        return {
            scrubber.scrub_text(str(k)): scrub_json_value(scrubber, v) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [scrub_json_value(scrubber, item) for item in value]
    return value


def _req_nonneg_int(data: Mapping[str, object], key: str, default: int) -> int:
    val = data.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValidationError("invalid_policy", f"Policy field '{key}' must be non-negative int.")
    return val


def _req_pos_int(data: Mapping[str, object], key: str, default: int, *, minimum: int = 1) -> int:
    val = data.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int) or val < minimum:
        raise ValidationError("invalid_policy", f"Policy field '{key}' must be >= {minimum}.")
    return val


def validate_glob_sequence(raw: object, label: str) -> tuple[str, ...]:
    """Validate a sequence of repo-relative glob patterns without NUL or traversal."""
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ValidationError("invalid_glob", f"{label} must be a list/tuple of glob strings.")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError("invalid_glob", f"{label} entries must be non-blank strings.")
        cleaned = item.strip()
        if "\x00" in cleaned or ".." in cleaned.replace("\\", "/").split("/"):
            raise ValidationError("invalid_glob", f"Traversal/NUL rejected in {label}: {item!r}")
        out.append(cleaned)
    return tuple(out)


def policy_from_mapping(data: Mapping[str, object] | None) -> CompanyPolicy:
    """Strictly parse and validate `CompanyPolicy` from a JSON mapping (fail-closed on typos)."""
    if not data:
        return CompanyPolicy()
    unknown = set(data) - _ALLOWED_POLICY_KEYS
    if unknown:
        raise ValidationError("invalid_policy", f"Unknown policy keys: {sorted(unknown)}")
    allow_pre = data.get("allow_agent_precheck_cmds", False)
    if not isinstance(allow_pre, bool):
        raise ValidationError("invalid_policy", "allow_agent_precheck_cmds must be bool.")
    return CompanyPolicy(
        daily_budget_micros=_req_nonneg_int(data, "daily_budget_micros", 25_000_000),
        monthly_budget_micros=_req_nonneg_int(data, "monthly_budget_micros", 500_000_000),
        financial_auto_approve_micros=_req_nonneg_int(data, "financial_auto_approve_micros", 0),
        financial_monthly_limit_micros=_req_nonneg_int(data, "financial_monthly_limit_micros", 0),
        max_concurrent_sessions=_req_pos_int(data, "max_concurrent_sessions", 3),
        session_timeout_seconds=_req_pos_int(data, "session_timeout_seconds", 900, minimum=10),
        max_submit_attempts_per_session=_req_pos_int(data, "max_submit_attempts_per_session", 5),
        max_children_per_task=_req_pos_int(data, "max_children_per_task", 8),
        max_failure_retries=_req_nonneg_int(data, "max_failure_retries", 1),
        max_triggers_per_agent=_req_pos_int(data, "max_triggers_per_agent", 16),
        min_trigger_interval_seconds=_req_pos_int(
            data, "min_trigger_interval_seconds", 300, minimum=1
        ),
        allow_agent_precheck_cmds=allow_pre,
        require_owner_approval_paths=validate_glob_sequence(
            data.get("require_owner_approval_paths", ()), "require_owner_approval_paths"
        ),
        require_non_author_review_paths=validate_glob_sequence(
            data.get("require_non_author_review_paths", ()), "require_non_author_review_paths"
        ),
    )


def policy_to_json(policy: CompanyPolicy) -> str:
    """Serialize `CompanyPolicy` canonically to JSON."""
    raw = asdict(policy)
    raw["require_owner_approval_paths"] = list(policy.require_owner_approval_paths)
    raw["require_non_author_review_paths"] = list(policy.require_non_author_review_paths)
    return json.dumps(raw, sort_keys=True)


def validate_slug(slug: str, label: str) -> str:
    """Validate lowercase slug format."""
    clean = slug.strip()
    if not SLUG_PATTERN.fullmatch(clean):
        raise ValidationError("invalid_slug", f"Invalid {label} slug: {slug!r}")
    return clean


def require_row(row: dict[str, object] | None, label: str) -> dict[str, object]:
    """Fail closed if an expected persisted SQLite row is unexpectedly missing."""
    if row is None:
        raise InvariantError("missing_persisted_row", f"Expected persisted {label} row.")
    return row


def _split_cron_step(atom: str, lo: int, hi: int) -> tuple[str, int, bool]:
    if "/" not in atom:
        return atom, 1, False
    base, _, raw_step = atom.partition("/")
    if "/" in raw_step or not raw_step.isdigit():
        raise ValidationError("invalid_schedule", f"Invalid cron step: {atom!r}")
    step = int(raw_step)
    if step < 1 or step > (hi - lo + 1):
        raise ValidationError("invalid_schedule", f"Cron step out of range: {atom!r}")
    return base, step, True


def _parse_cron_atom(atom: str, lo: int, hi: int) -> set[int]:
    if not atom:
        raise ValidationError("invalid_schedule", "Empty cron field token.")
    base, step, has_step = _split_cron_step(atom, lo, hi)
    if base == "*":
        return set(range(lo, hi + 1, step))
    if "-" in base:
        a_s, _, b_s = base.partition("-")
        if not a_s.isdigit() or not b_s.isdigit():
            raise ValidationError("invalid_schedule", f"Invalid cron range: {atom!r}")
        a, b = int(a_s), int(b_s)
        if not (lo <= a <= b <= hi):
            raise ValidationError("invalid_schedule", f"Cron range out of bounds: {atom!r}")
        return set(range(a, b + 1, step))
    if has_step or not base.isdigit():
        raise ValidationError("invalid_schedule", f"Invalid cron value: {atom!r}")
    val = int(base)
    if not (lo <= val <= hi):
        raise ValidationError("invalid_schedule", f"Cron value out of bounds: {atom!r}")
    return {val}


def parse_cron_field(field: str, lo: int, hi: int, *, wrap_sunday: bool = False) -> tuple[int, ...]:
    """Strictly parse and expand one 5-field cron token into sorted integer values."""
    if not field or len(field) > 64:
        raise ValidationError("invalid_schedule", f"Invalid cron field: {field!r}")
    vals: set[int] = set()
    for atom in field.split(","):
        vals.update(_parse_cron_atom(atom, lo, hi))
    if wrap_sunday and 7 in vals:
        vals.discard(7)
        vals.add(0)
    return tuple(sorted(vals))


_CRON_CYCLE_START_ORD: Final[int] = date(2024, 1, 1).toordinal()
_CRON_CYCLE_END_ORD: Final[int] = date(2052, 12, 31).toordinal()


def cron_matches_date(
    day: date,
    *,
    doms: frozenset[int],
    months: frozenset[int],
    dows: frozenset[int],
    dom_restricted: bool,
    dow_restricted: bool,
) -> bool:
    """Return whether `day` satisfies standard 5-field Vixie cron calendar fields."""
    if day.month not in months:
        return False
    cron_dow = (day.weekday() + 1) % 7
    if dom_restricted and dow_restricted:
        return (day.day in doms) or (cron_dow in dows)
    return (day.day in doms) and (cron_dow in dows)


def _min_cron_day_gap(
    doms: frozenset[int],
    months: frozenset[int],
    dows: frozenset[int],
    *,
    dom_restricted: bool,
    dow_restricted: bool,
) -> int | None:
    prev_ord: int | None = None
    min_gap: int | None = None
    for ordinal in range(_CRON_CYCLE_START_ORD, _CRON_CYCLE_END_ORD + 1):
        day = date.fromordinal(ordinal)
        if not cron_matches_date(
            day,
            doms=doms,
            months=months,
            dows=dows,
            dom_restricted=dom_restricted,
            dow_restricted=dow_restricted,
        ):
            continue
        if prev_ord is not None:
            gap = ordinal - prev_ord
            if min_gap is None or gap < min_gap:
                min_gap = gap
                if min_gap == 1:
                    return 1
        prev_ord = ordinal
    return min_gap


def validate_cron_min_interval(expr: str, min_interval_seconds: int) -> None:
    """Strictly expand all 5 cron fields and enforce minimum calendar-aware cadence."""
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValidationError("invalid_schedule", f"Expected 5-field cron expression: {expr!r}")
    minutes = parse_cron_field(parts[0], 0, 59)
    hours = parse_cron_field(parts[1], 0, 23)
    doms = frozenset(parse_cron_field(parts[2], 1, 31))
    months = frozenset(parse_cron_field(parts[3], 1, 12))
    dows = frozenset(parse_cron_field(parts[4], 0, 7, wrap_sunday=True))
    min_day_gap = _min_cron_day_gap(
        doms,
        months,
        dows,
        dom_restricted=parts[2] != "*",
        dow_restricted=parts[4] != "*",
    )
    if min_day_gap is None:
        raise ValidationError(
            "invalid_schedule", f"Cron expression never matches a calendar date: {expr!r}"
        )
    day_slots = [h * 60 + m for h in hours for m in minutes]
    candidates = [min_day_gap * 1440 - day_slots[-1] + day_slots[0]]
    if len(day_slots) >= 2:
        candidates.extend(b - a for a, b in itertools.pairwise(day_slots))
    min_minutes = min(candidates)
    if min_minutes * 60 < min_interval_seconds:
        raise ValidationError(
            "trigger_interval_too_short",
            f"Cron cadence ({min_minutes * 60}s) is below policy min {min_interval_seconds}s.",
        )


def validate_timer_schedule(
    schedule_expr: str, next_fire_at: str, now_utc: datetime, min_interval_seconds: int
) -> None:
    """Validate one-shot timer timestamp equality and minimum lead time."""
    try:
        sched_dt = parse_utc(schedule_expr)
        fire_dt = parse_utc(next_fire_at)
    except ValueError as exc:
        raise ValidationError("invalid_schedule", "Timer schedule must be UTC ISO-8601.") from exc
    if sched_dt != fire_dt:
        raise ValidationError(
            "invalid_schedule", "Timer schedule_expr must match next_fire_at timestamp."
        )
    if fire_dt < now_utc + timedelta(seconds=min_interval_seconds):
        raise ValidationError(
            "trigger_interval_too_short",
            f"Timer next_fire_at must be at least {min_interval_seconds}s in the future.",
        )


def validate_precheck_cmd(precheck_cmd: object) -> list[str] | None:
    """Validate an explicit argv list (`shell=False`) for trigger pre-checks."""
    if precheck_cmd is None:
        return None
    if isinstance(precheck_cmd, (str, bytes)) or not isinstance(precheck_cmd, (list, tuple)):
        raise ValidationError("invalid_precheck_cmd", "precheck_cmd must be an argv list.")
    if not precheck_cmd or not all(
        isinstance(a, str) and a and "\x00" not in a for a in precheck_cmd
    ):
        raise ValidationError(
            "invalid_precheck_cmd", "precheck_cmd requires non-empty NUL-free str."
        )
    if not precheck_cmd[0].strip():
        raise ValidationError("invalid_precheck_cmd", "precheck_cmd executable cannot be blank.")
    return list(precheck_cmd)


def validate_str_list(raw: object, label: str, *, allow_empty: bool = False) -> list[str]:
    """Validate a sequence of non-blank strings."""
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ValidationError("invalid_connector", f"{label} must be a sequence of strings.")
    out = [x.strip() for x in raw if isinstance(x, str) and x.strip()]
    if len(out) != len(raw) or (not allow_empty and not out):
        raise ValidationError("invalid_connector", f"{label} requires non-blank string entries.")
    return out


def _validate_single_host(raw: str) -> str:
    host = raw.strip().lower().rstrip(".")
    if not host or len(host) > 253 or has_ctl(host) or any(c.isspace() for c in host):
        raise ValidationError("invalid_connector_host", f"Invalid host: {raw!r}")
    if any(ch in host for ch in ("/", "*", "@", "?", "#", "\\", "\x00")):
        raise ValidationError("invalid_connector_host", f"Forbidden host characters: {raw!r}")
    if ":" in host:
        bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
        try:
            return str(ipaddress.IPv6Address(bare))
        except ValueError as exc:
            raise ValidationError("invalid_connector_host", f"Invalid host/port: {raw!r}") from exc
    labels = host.split(".")
    if any(not _HOST_LABEL_RE.fullmatch(lbl) for lbl in labels):
        raise ValidationError("invalid_connector_host", f"Invalid hostname syntax: {raw!r}")
    return host


def validate_allowed_hosts(raw: Sequence[str]) -> list[str]:
    """Validate connector `allowed_hosts` entries as clean canonical hostnames or IPs."""
    return [_validate_single_host(h) for h in validate_str_list(raw, "allowed_hosts")]


def validate_connector_path_glob(raw_path: str) -> str:
    """Validate a connector HTTP path glob, rejecting fragments, backslashes, and traversal."""
    p = raw_path.strip()
    if (
        not p.startswith("/")
        or has_ctl(p)
        or any(c.isspace() for c in p)
        or any(ch in p for ch in ("#", "\\", "\x00"))
        or ".." in p.split("/")
    ):
        raise ValidationError(
            "invalid_connector_path", f"Invalid connector path glob: {raw_path!r}"
        )
    normalize_http_path(p.replace("*", "x").replace("?", "x"))
    return p


def _validate_rule_matchers(rule: Mapping[str, object]) -> None:
    if "path_globs" in rule:
        for p in validate_str_list(rule["path_globs"], "rule.path_globs", allow_empty=True):
            validate_connector_path_glob(p)
    if "methods" in rule:
        for m in validate_str_list(rule["methods"], "rule.methods", allow_empty=True):
            if not HTTP_METHOD_RE.fullmatch(m.upper()):
                raise ValidationError("invalid_connector_rule", f"Invalid HTTP method: {m!r}")
    if "tool_names" in rule:
        validate_str_list(rule["tool_names"], "rule.tool_names", allow_empty=True)
    if "amount_field" in rule:
        af = rule["amount_field"]
        if af is not None and (not isinstance(af, str) or not af.strip() or has_ctl(af)):
            raise ValidationError(
                "invalid_connector_rule", "rule.amount_field must be None or non-blank str."
            )


def _validate_single_operation_rule(idx: int, rule: object) -> dict[str, object]:
    if not isinstance(rule, Mapping):
        raise ValidationError("invalid_connector_rule", f"Rule #{idx} must be an object.")
    unknown = set(rule) - _ALLOWED_RULE_KEYS
    if unknown:
        raise ValidationError("invalid_connector_rule", f"Rule #{idx} unknown keys: {unknown}")
    if rule.get("action_risk") not in _VALID_ACTION_RISKS:
        raise ValidationError("invalid_connector_rule", f"Rule #{idx} invalid action_risk.")
    if not isinstance(rule.get("requires_approval", False), bool):
        raise ValidationError("invalid_connector_rule", f"Rule #{idx} requires_approval bool.")
    _validate_rule_matchers(rule)
    return dict(rule)


def validate_operation_rules(rules: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Validate server-owned connector operation classification rules."""
    return [_validate_single_operation_rule(idx, rule) for idx, rule in enumerate(rules)]


def _validate_basic_auth(auth: Mapping[str, object], scrubber: SecretScrubber) -> dict[str, object]:
    if set(auth) != {"kind", "username"}:
        raise ValidationError("invalid_auth_injection", "basic auth requires {'kind','username'}.")
    user = auth.get("username")
    if (
        not isinstance(user, str)
        or not user.strip()
        or ":" in user
        or has_ctl(user)
        or scrubber.contains_secret(user)
    ):
        raise ValidationError("invalid_auth_injection", "Invalid Basic auth username.")
    return {"kind": "basic", "username": user}


def _validate_header_auth(
    auth: Mapping[str, object], scrubber: SecretScrubber
) -> dict[str, object]:
    if not set(auth).issubset({"kind", "name", "prefix"}) or "name" not in auth:
        raise ValidationError("invalid_auth_injection", "Invalid keys for header auth.")
    name = auth.get("name")
    if not isinstance(name, str) or not _HEADER_NAME_RE.fullmatch(name.strip()):
        raise ValidationError("invalid_auth_injection", "Invalid auth header name.")
    out: dict[str, object] = {"kind": "header", "name": name.strip()}
    if "prefix" in auth:
        prefix = auth["prefix"]
        if not isinstance(prefix, str) or has_ctl(prefix) or scrubber.contains_secret(prefix):
            raise ValidationError("invalid_auth_injection", "Invalid auth header prefix.")
        out["prefix"] = prefix
    return out


def validate_auth_injection(
    auth: Mapping[str, object] | None, *, has_secret: bool, scrubber: SecretScrubber
) -> dict[str, object]:
    """Validate per-kind connector `auth_injection` config with strict key allowlists."""
    if not auth:
        return {}
    if not has_secret:
        raise ValidationError("invalid_auth_injection", "auth_injection requires active secret_id.")
    kind = auth.get("kind")
    if kind == "bearer":
        if set(auth) != {"kind"}:
            raise ValidationError("invalid_auth_injection", "bearer auth accepts only {'kind'}.")
        return {"kind": "bearer"}
    if kind == "basic":
        return _validate_basic_auth(auth, scrubber)
    if kind == "header":
        return _validate_header_auth(auth, scrubber)
    raise ValidationError("invalid_auth_injection", f"Unsupported auth_injection kind: {kind!r}")
