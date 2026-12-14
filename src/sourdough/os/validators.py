"""Pure L2 validation, policy parsing, cron schedule checks, and JSON secret-scrub helpers."""

from __future__ import annotations

import ipaddress
import itertools
import json
import re
from collections.abc import Mapping
from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator
from pydantic import ValidationError as PydanticValidationError

from sourdough.kernel.clock import parse_utc
from sourdough.kernel.errors import InvariantError, ValidationError, format_pydantic_errors
from sourdough.kernel.ids import SLUG_PATTERN
from sourdough.kernel.policy import normalize_http_path
from sourdough.kernel.types import ActionRisk, CompanyPolicy

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.boundary.secrets import SecretScrubber

VALID_HARNESSES: Final[frozenset[str]] = frozenset({"codex", "claude", "gemini", "scripted"})
VALID_AGENT_STATUSES: Final[frozenset[str]] = frozenset({"active", "paused", "retired"})
VALID_SECRET_SCOPES: Final[frozenset[str]] = frozenset({"connector", "llm_provider"})
VALID_CONNECTOR_KINDS: Final[frozenset[str]] = frozenset({"http", "mcp"})
VALID_TRIGGER_KINDS: Final[frozenset[str]] = frozenset({"cron", "timer"})
VALID_FINDING_STATUSES: Final[frozenset[str]] = frozenset({"open", "acknowledged", "dismissed"})
VALID_FINDING_SEVERITIES: Final[frozenset[str]] = frozenset({"info", "warning", "critical"})
HTTP_METHOD_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{2,16}\Z")
_HEADER_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,64}\Z")
_HOST_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_FORBIDDEN_AUTH_HEADERS: Final[frozenset[str]] = frozenset(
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


class _CompanyPolicyModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)

    daily_budget_micros: int = Field(default=25_000_000, ge=0)
    monthly_budget_micros: int = Field(default=500_000_000, ge=0)
    financial_auto_approve_micros: int = Field(default=0, ge=0)
    financial_monthly_limit_micros: int = Field(default=0, ge=0)
    max_concurrent_sessions: int = Field(default=3, ge=1)
    session_timeout_seconds: int = Field(default=900, ge=10)
    max_submit_attempts_per_session: int = Field(default=5, ge=1)
    max_children_per_task: int = Field(default=8, ge=1)
    max_failure_retries: int = Field(default=1, ge=0)
    max_triggers_per_agent: int = Field(default=16, ge=1)
    min_trigger_interval_seconds: int = Field(default=300, ge=1)
    allow_agent_precheck_cmds: bool = False
    require_owner_approval_paths: tuple[str, ...] = ()
    require_non_author_review_paths: tuple[str, ...] = ()

    @field_validator(
        "require_owner_approval_paths", "require_non_author_review_paths", mode="before"
    )
    @classmethod
    def _coerce_globs(cls, value: object) -> tuple[str, ...]:
        return validate_glob_sequence(value, "policy_paths")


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
    """Strictly parse and validate `CompanyPolicy` via Pydantic v2 (fail-closed on typos)."""
    if not data:
        return CompanyPolicy()
    try:
        m = _CompanyPolicyModel.model_validate(dict(data))
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_policy", f"Invalid policy configuration: {format_pydantic_errors(exc)}"
        ) from exc
    return CompanyPolicy(
        daily_budget_micros=m.daily_budget_micros,
        monthly_budget_micros=m.monthly_budget_micros,
        financial_auto_approve_micros=m.financial_auto_approve_micros,
        financial_monthly_limit_micros=m.financial_monthly_limit_micros,
        max_concurrent_sessions=m.max_concurrent_sessions,
        session_timeout_seconds=m.session_timeout_seconds,
        max_submit_attempts_per_session=m.max_submit_attempts_per_session,
        max_children_per_task=m.max_children_per_task,
        max_failure_retries=m.max_failure_retries,
        max_triggers_per_agent=m.max_triggers_per_agent,
        min_trigger_interval_seconds=m.min_trigger_interval_seconds,
        allow_agent_precheck_cmds=m.allow_agent_precheck_cmds,
        require_owner_approval_paths=m.require_owner_approval_paths,
        require_non_author_review_paths=m.require_non_author_review_paths,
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


def validate_page_bounds(
    limit: int, offset: int, *, max_limit: int = 1_000, max_offset: int = 100_000
) -> tuple[int, int]:
    """Validate integer pagination bounds failing closed on bools, negatives, or overflows."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= max_limit):
        raise ValidationError("invalid_limit", f"limit must be int in 1..{max_limit}.")
    if isinstance(offset, bool) or not isinstance(offset, int) or not (0 <= offset <= max_offset):
        raise ValidationError("invalid_offset", f"offset must be int in 0..{max_offset}.")
    return limit, offset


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


class _OperationRuleModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)

    action_risk: ActionRisk
    requires_approval: bool = False
    methods: list[str] | None = None
    path_globs: list[str] | None = None
    tool_names: list[str] | None = None
    amount_field: str | None = None

    @field_validator("methods", mode="before")
    @classmethod
    def _check_methods(cls, value: object) -> list[str]:
        cleaned = validate_str_list(value, "rule.methods", allow_empty=True)
        for m in cleaned:
            if not HTTP_METHOD_RE.fullmatch(m.upper()):
                raise ValueError("Invalid HTTP method in rule.methods.")
        return cleaned

    @field_validator("path_globs", mode="before")
    @classmethod
    def _check_path_globs(cls, value: object) -> list[str]:
        return [
            validate_connector_path_glob(p)
            for p in validate_str_list(value, "rule.path_globs", allow_empty=True)
        ]

    @field_validator("tool_names", mode="before")
    @classmethod
    def _check_tool_names(cls, value: object) -> list[str]:
        return validate_str_list(value, "rule.tool_names", allow_empty=True)

    @field_validator("amount_field")
    @classmethod
    def _check_amount_field(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or has_ctl(value)):
            raise ValueError("rule.amount_field must be None or non-blank str.")
        return value


def validate_operation_rules(rules: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Validate server-owned connector operation classification rules via Pydantic v2."""
    out: list[dict[str, object]] = []
    for idx, rule in enumerate(rules):
        if not isinstance(rule, Mapping):
            raise ValidationError("invalid_connector_rule", f"Rule #{idx} must be an object.")
        try:
            parsed = _OperationRuleModel.model_validate(dict(rule))
        except PydanticValidationError as exc:
            raise ValidationError(
                "invalid_connector_rule", f"Rule #{idx}: {format_pydantic_errors(exc)}"
            ) from exc
        out.append(parsed.model_dump(exclude_none=True))
    return out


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
        if not value.strip() or ":" in value or has_ctl(value):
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
        if not _HEADER_NAME_RE.fullmatch(clean) or clean.lower() in _FORBIDDEN_AUTH_HEADERS:
            raise ValueError("Invalid or forbidden auth header name.")
        return clean

    @field_validator("prefix")
    @classmethod
    def _check_prefix(cls, value: str | None) -> str | None:
        if value is not None and has_ctl(value):
            raise ValueError("Invalid auth header prefix.")
        return value


_AUTH_INJECTION_ADAPTER: Final[
    TypeAdapter[_BearerAuthModel | _BasicAuthModel | _HeaderAuthModel]
] = TypeAdapter(
    Annotated[_BearerAuthModel | _BasicAuthModel | _HeaderAuthModel, Field(discriminator="kind")]
)


def validate_auth_injection(
    auth: Mapping[str, object] | None, *, has_secret: bool, scrubber: SecretScrubber
) -> dict[str, object]:
    """Validate per-kind connector `auth_injection` config via Pydantic discriminated union."""
    if not auth:
        return {}
    if not has_secret:
        raise ValidationError("invalid_auth_injection", "auth_injection requires active secret_id.")
    try:
        parsed = _AUTH_INJECTION_ADAPTER.validate_python(dict(auth))
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_auth_injection", f"Invalid auth_injection: {format_pydantic_errors(exc)}"
        ) from exc
    if isinstance(parsed, _BasicAuthModel) and scrubber.contains_secret(parsed.username):
        raise ValidationError("invalid_auth_injection", "Invalid Basic auth username.")
    if (
        isinstance(parsed, _HeaderAuthModel)
        and parsed.prefix is not None
        and scrubber.contains_secret(parsed.prefix)
    ):
        raise ValidationError("invalid_auth_injection", "Invalid auth header prefix.")
    return parsed.model_dump(exclude_none=True)
